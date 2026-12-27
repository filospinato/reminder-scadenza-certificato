import smtplib
import sys
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from reminder_certificati import runtime_cli
from reminder_certificati.admin_initializer import TrasportoStrutturaMemoria
from reminder_certificati.admin_schema import crea_schema_amministrativo
from reminder_certificati.admin_store import COLONNE_NOTIFICHE
from reminder_certificati.data_sources import SorgenteMemoria
from reminder_certificati.email_templates import ConfigurazioneEmail
from reminder_certificati.monitoring import AnomalieMemoria, DashboardMemoria
from reminder_certificati.notifications_sheets import (
    ArchivioNotificheGoogleSheets,
    TrasportoNotificheMemoria,
)
from reminder_certificati.smtp_transport import TrasportoEmailMemoria, TrasportoSmtpMdaemon
from reminder_certificati.orchestrator import ModalitaEsecuzione
from reminder_certificati.registry import StatoNotifica
from reminder_certificati.runtime_config import ConfigurazioneRuntime


def test_setup_admin_richiede_spreadsheet_id() -> None:
    parser = runtime_cli.build_parser()
    with pytest.raises(SystemExit):
        parser.parse_args(["setup-admin"])
    args = parser.parse_args(["setup-admin", "--spreadsheet-id", "synthetic-sheet"])
    assert args.spreadsheet_id == "synthetic-sheet"
    assert args.apply is False


def test_cli_espone_solo_le_operazioni_semplici() -> None:
    parser = runtime_cli.build_parser()
    for comando in (
        "setup-admin",
        "check",
        "registry-check",
        "test-smtp",
        "produzione",
    ):
        args = [comando]
        if comando == "setup-admin":
            args.extend(["--spreadsheet-id", "admin"])
        assert parser.parse_args(args).comando == comando

    for comando in (
        "init-admin",
        "migrate-admin",
        "preflight",
        "review-registry",
        "dry-run",
    ):
        with pytest.raises(SystemExit):
            parser.parse_args([comando])


def test_cli_non_accetta_vecchie_conferme() -> None:
    parser = runtime_cli.build_parser()
    for args in (
        ["test-smtp", "--confirm-email-delivery"],
        ["registry-check", "--confirm-synthetic-write"],
        ["setup-admin", "--spreadsheet-id", "admin", "--confirm-migration"],
    ):
        with pytest.raises(SystemExit):
            parser.parse_args(args)


def test_produzione_accetta_un_limite_solo_tra_uno_e_cinquanta() -> None:
    parser = runtime_cli.build_parser()

    assert parser.parse_args(["produzione"]).max_sends is None
    assert parser.parse_args(["produzione", "--max-sends", "1"]).max_sends == 1
    assert parser.parse_args(["produzione", "--max-sends", "50"]).max_sends == 50
    for valore in ("-1", "0", "51", "non-intero"):
        with pytest.raises(SystemExit):
            parser.parse_args(["produzione", "--max-sends", valore])


def test_data_operativa_usa_il_fuso_europe_rome() -> None:
    assert (
        runtime_cli._oggi_operativo(datetime(2026, 7, 21, 22, 30, tzinfo=timezone.utc)).isoformat()
        == "2026-07-22"
    )


def _righe_sintetiche(numero):
    return [
        [
            f"SYN-{i}",
            "NomeRiservato",
            "Prova",
            f"prova{i}@example.invalid",
            "2026-08-01",
            "true",
            "",
            "",
        ]
        for i in range(numero)
    ]


def _predisponi_run_fake(monkeypatch, *, attiva, righe=()):
    risorse = SimpleNamespace(admin_spreadsheet_id="admin")
    schema = crea_schema_amministrativo()
    componenti = SimpleNamespace(
        trasporto_struttura=TrasportoStrutturaMemoria(
            spreadsheet={"admin": {tab.nome: [list(tab.intestazioni)] for tab in schema.tab}},
            ordine_tab={"admin": [tab.nome for tab in schema.tab]},
        ),
        lettore=object(),
        archivio_notifiche=ArchivioNotificheGoogleSheets(
            TrasportoNotificheMemoria([list(COLONNE_NOTIFICHE)]),
            spreadsheet_id="admin",
        ),
        sorgente_operativo=SorgenteMemoria(
            [runtime_cli.MAPPATURA_OPERATIVO_REALE.obbligatorie, *righe]
        ),
        dashboard=DashboardMemoria(),
        anomalie=AnomalieMemoria(),
    )
    config = ConfigurazioneRuntime(
        automazione_attiva=attiva,
        giorni_preavviso=30,
        destinatario_override="override@example.invalid",
        email=ConfigurazioneEmail(),
    )
    monkeypatch.setattr(
        runtime_cli.ConfigurazioneRisorseGoogle, "da_ambiente", lambda ambiente: risorse
    )
    monkeypatch.setattr(runtime_cli, "costruisci_servizio_sheets", lambda: object())
    monkeypatch.setattr(runtime_cli, "costruisci_componenti_google", lambda **kwargs: componenti)
    monkeypatch.setattr(runtime_cli, "leggi_matrice_config", lambda **kwargs: [[]])
    monkeypatch.setattr(runtime_cli, "carica_configurazione", lambda matrice: config)
    return componenti


def test_produzione_spenta_non_inizializza_smtp(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _predisponi_run_fake(
        monkeypatch,
        attiva=False,
    )

    def smtp_vietato(_ambiente):
        raise AssertionError("SMTP non deve essere inizializzato")

    monkeypatch.setattr(runtime_cli.ConfigurazioneSmtp, "da_ambiente", smtp_vietato)
    risultato = runtime_cli._run(
        modalita=ModalitaEsecuzione.PRODUZIONE,
        oggi=runtime_cli.date(2026, 7, 20),
        ambiente={},
    )

    assert risultato == 0
    output = capsys.readouterr().out
    assert '"status": "DISATTIVATO"' in output
    assert '"status_label": "Invio automatico spento"' in output


def test_test_smtp_inizializza_smtp_anche_con_automazione_spenta(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _predisponi_run_fake(
        monkeypatch,
        attiva=False,
        righe=_righe_sintetiche(1),
    )
    configurazione_smtp = object()
    monkeypatch.setattr(
        runtime_cli.ConfigurazioneSmtp,
        "da_ambiente",
        lambda ambiente: configurazione_smtp,
    )
    trasporto = TrasportoEmailMemoria()
    monkeypatch.setattr(
        runtime_cli,
        "TrasportoSmtpMdaemon",
        lambda config: trasporto,
    )

    assert (
        runtime_cli._run(
            modalita=ModalitaEsecuzione.TEST_SMTP,
            oggi=runtime_cli.date(2026, 7, 20),
            ambiente={},
        )
        == 0
    )


def test_attenzione_restituisce_exit_code_non_zero(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _predisponi_run_fake(
        monkeypatch,
        attiva=False,
        righe=[["SYN", "", "", "", "2026-08-01", "true", "", ""]],
    )
    risultato = runtime_cli._run(
        modalita=ModalitaEsecuzione.DRY_RUN,
        oggi=runtime_cli.date(2026, 7, 20),
        ambiente={},
    )
    assert risultato == 3


@pytest.mark.parametrize("limite", [None, 1, 5, 10, 50])
def test_limite_di_produzione_passato_all_orchestratore(
    monkeypatch: pytest.MonkeyPatch,
    limite: int | None,
) -> None:
    _predisponi_run_fake(
        monkeypatch,
        attiva=False,
    )
    configurazione = ConfigurazioneRuntime(
        automazione_attiva=False,
        giorni_preavviso=30,
        destinatario_override=None,
        email=ConfigurazioneEmail(),
    )
    monkeypatch.setattr(
        runtime_cli,
        "carica_configurazione",
        lambda matrice: configurazione,
    )
    limite_osservato: list[int] = []

    class OrchestratoreFake:
        def __init__(self, **kwargs) -> None:
            limite_osservato.append(kwargs["configurazione"].limite_invii_per_esecuzione)

        def esegui(self, **kwargs):
            return SimpleNamespace(
                modalita=ModalitaEsecuzione.PRODUZIONE,
                stato="DISATTIVATO",
                preflight_smtp="non eseguita",
                righe_lette=0,
                righe_valide=0,
                anomalie=0,
                candidati=0,
                notifiche_gia_presenti=0,
                messaggi_composti=0,
                invii_tentati=0,
                invii_riusciti=0,
                invii_falliti=0,
                esiti_incerti=0,
            )

    monkeypatch.setattr(runtime_cli, "OrchestratoreReminder", OrchestratoreFake)

    assert (
        runtime_cli._run(
            modalita=ModalitaEsecuzione.PRODUZIONE,
            oggi=runtime_cli.date(2026, 7, 20),
            ambiente={},
            limite_invii=limite,
        )
        == 0
    )
    assert limite_osservato == [50 if limite is None else limite]


def test_revisione_registro_segnala_anche_errori_permanenti(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    riga = SimpleNamespace(
        stato=StatoNotifica.FAILED_PERMANENT,
        aggiornato_il=datetime(2026, 7, 20, tzinfo=timezone.utc),
    )

    class RegistroFake:
        def __init__(self, *args, **kwargs) -> None:
            pass

        def elenca(self):
            return (riga,)

        def tentativi_esauriti(self, elemento) -> bool:
            return False

    monkeypatch.setattr(
        runtime_cli.ConfigurazioneRisorseGoogle,
        "da_ambiente",
        lambda ambiente, **kwargs: SimpleNamespace(admin_spreadsheet_id="admin"),
    )
    monkeypatch.setattr(runtime_cli, "costruisci_servizio_sheets", lambda: object())
    monkeypatch.setattr(
        runtime_cli,
        "TrasportoNotificheGoogleApi",
        lambda servizio: object(),
    )
    monkeypatch.setattr(
        runtime_cli,
        "ArchivioNotificheGoogleSheets",
        lambda **kwargs: object(),
    )
    monkeypatch.setattr(runtime_cli, "RegistroPersistente", RegistroFake)

    assert runtime_cli._review_registry(ambiente={}, stale_hours=24) == 2
    assert '"permanent_failure_count": 1' in capsys.readouterr().out


def test_errore_cli_non_stampa_notification_id(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["reminder-certificati", "check"])

    def fallisce(*args, **kwargs):
        raise RuntimeError("duplicato A-123|2026-08-01|REMINDER_30")

    monkeypatch.setattr(runtime_cli, "_check", fallisce)
    assert runtime_cli.main() == 2
    messaggio = capsys.readouterr().err
    assert "A-123" not in messaggio
    assert "RUNTIME_ERROR" in messaggio


def _produzione_simulata(monkeypatch, tmp_path, numero=3):
    componenti = _predisponi_run_fake(monkeypatch, attiva=True, righe=_righe_sintetiche(numero))
    riepilogo = tmp_path / "summary.md"
    for nome, valore in {
        "SMTP_HOST": "smtp.example.invalid",
        "SMTP_FROM": "account@example.invalid",
        "SMTP_USERNAME": "account@example.invalid",
        "SMTP_PASSWORD": "segreto-sintetico",
        "GITHUB_ACTIONS": "true",
        "GITHUB_STEP_SUMMARY": str(riepilogo),
    }.items():
        monkeypatch.setenv(nome, valore)
    server = Mock(spec=smtplib.SMTP)
    server.send_message.return_value = {}
    monkeypatch.setattr(
        runtime_cli,
        "TrasportoSmtpMdaemon",
        lambda config: TrasportoSmtpMdaemon(
            config,
            smtp_factory=lambda *a, **kw: server,
        ),
    )
    monkeypatch.setattr(
        sys, "argv", ["reminder-certificati", "produzione", "--today", "2026-07-20"]
    )
    return componenti, server, riepilogo


@pytest.mark.parametrize(
    ("smtp", "risposta", "codice", "natura"),
    [
        (454, "temporarily unavailable", "SMTP_AUTH_FAILED", "temporaneo"),
        (535, "invalid credentials", "SMTP_AUTH_FAILED", "permanente"),
        (535, "Account must change password", "SMTP_PASSWORD_EXPIRED", "permanente"),
    ],
)
def test_preflight_fallito_non_prenota_e_pubblica_solo_diagnostica_controllata(
    monkeypatch,
    tmp_path,
    capsys,
    smtp,
    risposta,
    codice,
    natura,
):
    componenti, server, riepilogo = _produzione_simulata(monkeypatch, tmp_path)
    dati_riservati = [
        "prova0@example.invalid",
        "NomeRiservato",
        "SYN-0",
        "account@example.invalid",
        "segreto-sintetico",
        "testo-integrale-server",
        "ghp_sintetico",
        "::warning::iniettato",
    ]
    risposta_server = risposta + "\r\n" + " ".join(dati_riservati)
    server.login.side_effect = smtplib.SMTPAuthenticationError(smtp, risposta_server.encode())
    assert runtime_cli.main() == 2
    server.login.assert_called_once()
    server.send_message.assert_not_called()
    assert componenti.archivio_notifiche.trasporto.letture == 0
    assert componenti.archivio_notifiche.ricarica() == ()
    assert componenti.dashboard.ultima.codice_errore == codice
    assert componenti.dashboard.ultima.invii_tentati == 0
    (anomalia,) = componenti.anomalie.snapshot()
    assert anomalia.codice == codice
    assert anomalia.riga_sorgente is None
    log = capsys.readouterr()
    summary = riepilogo.read_text()
    assert "::error title=SMTP" in log.out
    for testo in (log.out, summary, anomalia.messaggio):
        for atteso in (codice, natura, "AUTH", str(smtp), "servizio", "REMINDER_SMTP_PASSWORD"):
            assert atteso in testo
    for dato in dati_riservati:
        assert dato not in log.out + log.err + summary + anomalia.messaggio
    server.login.side_effect = None
    assert runtime_cli.main() == 0
    assert all(
        r.stato is StatoNotifica.SENT and r.tentativi == 1
        for r in componenti.archivio_notifiche.ricarica()
    )
    assert server.send_message.call_count == 3


def test_preflight_anche_senza_candidati_e_con_soli_gia_inviati(monkeypatch, tmp_path):
    componenti, server, riepilogo = _produzione_simulata(monkeypatch, tmp_path, numero=0)
    assert runtime_cli.main() == 0
    server.login.assert_called_once()
    server.send_message.assert_not_called()
    assert "Verifica preventiva SMTP riuscita. Candidati 0" in riepilogo.read_text()
    assert componenti.archivio_notifiche.ricarica() == ()

    componenti, server, _ = _produzione_simulata(monkeypatch, tmp_path, numero=1)
    assert runtime_cli.main() == 0
    server.reset_mock()
    assert runtime_cli.main() == 0
    server.login.assert_called_once()
    server.send_message.assert_not_called()
    assert componenti.dashboard.ultima.notifiche_gia_presenti == 1


def test_auth_persa_nel_batch_ferma_subito_e_riusa_il_tentativo(monkeypatch, tmp_path):
    componenti, server, _ = _produzione_simulata(monkeypatch, tmp_path)
    # Prima sessione di sola verifica, seconda di invio, terza respinta.
    server.login.side_effect = [None, None, smtplib.SMTPAuthenticationError(535, b"denied")]

    def accetta_solo_prenotata(*args, **kwargs):
        assert any(r.stato is StatoNotifica.SENDING for r in componenti.archivio_notifiche.elenca())
        return {}

    server.send_message.side_effect = accetta_solo_prenotata
    assert runtime_cli.main() == 2
    assert server.login.call_count == 3
    server.send_message.assert_called_once()
    prima, sospesa = componenti.archivio_notifiche.ricarica()
    assert prima.stato is StatoNotifica.SENT
    assert sospesa.stato is StatoNotifica.FAILED_RETRYABLE
    assert "SMTP_AUTH_FAILED" in sospesa.errore
    assert componenti.dashboard.ultima.codice_errore == "SMTP_AUTH_FAILED"
    assert componenti.anomalie.snapshot()[0].riga_sorgente is None
    server.login.side_effect = None
    assert runtime_cli.main() == 0
    righe = componenti.archivio_notifiche.ricarica()
    assert len(righe) == server.send_message.call_count == 3
    assert all(r.stato is StatoNotifica.SENT and r.tentativi == 1 for r in righe)
    assert righe[0] == prima


@pytest.mark.parametrize(
    ("errore", "stato", "codice", "uscita"),
    [
        (
            smtplib.SMTPRecipientsRefused({"prova0@example.invalid": (550, b"private")}),
            StatoNotifica.FAILED_PERMANENT,
            "SMTP_RECIPIENT_REFUSED",
            3,
        ),
        (
            smtplib.SMTPServerDisconnected("private"),
            StatoNotifica.UNKNOWN_REVIEW_REQUIRED,
            "SMTP_OUTCOME_UNCERTAIN",
            4,
        ),
    ],
)
def test_singola_notifica_fallita_non_blocca_o_duplica_le_altre(
    monkeypatch,
    tmp_path,
    errore,
    stato,
    codice,
    uscita,
):
    componenti, server, riepilogo = _produzione_simulata(monkeypatch, tmp_path, numero=2)
    server.send_message.side_effect = [errore, {}]
    assert runtime_cli.main() == uscita
    fallita, inviata = componenti.archivio_notifiche.ricarica()
    assert fallita.stato is stato and fallita.tentativi == 1
    assert codice in fallita.errore
    assert inviata.stato is StatoNotifica.SENT
    assert componenti.dashboard.ultima.codice_errore == codice
    (anomalia,) = componenti.anomalie.snapshot()
    assert anomalia.riga_sorgente == 2
    assert "singola notifica" in anomalia.messaggio
    assert codice in riepilogo.read_text()
    assert runtime_cli.main() == 0
    assert server.send_message.call_count == 2
    assert componenti.archivio_notifiche.ricarica() == (fallita, inviata)


def test_config_smtp_incompleta_prima_del_login(monkeypatch, tmp_path):
    componenti, server, riepilogo = _produzione_simulata(monkeypatch, tmp_path)
    monkeypatch.delenv("SMTP_PASSWORD")
    assert runtime_cli.main() == 2
    assert "SMTP_CONFIGURATION_ERROR" in riepilogo.read_text()
    assert componenti.dashboard.ultima.invii_tentati == 0
    assert componenti.archivio_notifiche.ricarica() == ()
    server.login.assert_not_called()


def test_mancata_conferma_su_sheets_blocca_e_protegge_il_messaggio_accettato(monkeypatch, tmp_path):
    componenti, server, riepilogo = _produzione_simulata(monkeypatch, tmp_path)

    def fallisce(**kwargs):
        raise OSError("dato-riservato")

    monkeypatch.setattr(
        TrasportoNotificheMemoria, "aggiorna_riga", lambda self, **kw: fallisce(**kw)
    )
    assert runtime_cli.main() == 4
    assert componenti.dashboard.ultima.esiti_incerti == 1
    assert componenti.dashboard.ultima.codice_errore == "REGISTRY_ERROR"
    assert "dato-riservato" not in riepilogo.read_text()
    server.send_message.assert_called_once()
    (riga,) = componenti.archivio_notifiche.ricarica()
    assert riga.stato is StatoNotifica.SENDING
    assert not runtime_cli.RegistroPersistente(componenti.archivio_notifiche, "test").puo_prenotare(
        riga.notification_id
    )


@pytest.mark.parametrize(
    ("origine", "codice"),
    [
        ("credenziali", "GOOGLE_AUTH_FAILED"),
        ("permessi", "GOOGLE_SHEETS_ERROR"),
    ],
)
def test_errore_google_prima_di_smtp_evidente_anche_senza_fogli(
    monkeypatch,
    tmp_path,
    capsys,
    origine,
    codice,
):
    from google.auth.exceptions import RefreshError
    from googleapiclient.errors import HttpError
    from httplib2 import Response

    componenti, server, riepilogo = _produzione_simulata(monkeypatch, tmp_path)

    def fallisce(*args, **kwargs):
        if origine == "credenziali":
            try:
                raise RefreshError("token-riservato")
            except RefreshError as exc:
                raise RuntimeError("risposta-riservata") from exc
        raise HttpError(Response({"status": "403"}), b"risposta-riservata", uri="id-riservato")

    monkeypatch.setattr(runtime_cli, "leggi_matrice_config", fallisce)
    assert runtime_cli.main() == 2
    assert componenti.dashboard.ultima is None
    server.login.assert_not_called()
    output = capsys.readouterr().out + riepilogo.read_text()
    assert codice in output
    assert "servizio" in output
    assert "riservat" not in output


def test_diagnosi_autenticazione_indica_solo_il_percorso_wif_oidc(monkeypatch, tmp_path, capsys):
    from googleapiclient.errors import HttpError
    from httplib2 import Response

    componenti, server, riepilogo = _produzione_simulata(monkeypatch, tmp_path)
    errore = HttpError(Response({"status": "401"}), b"dato-riservato")
    monkeypatch.setattr(runtime_cli, "leggi_matrice_config", Mock(side_effect=errore))

    assert runtime_cli.main() == 2
    assert server.mock_calls == []
    assert componenti.archivio_notifiche.ricarica() == ()
    for testo in (capsys.readouterr().out, riepilogo.read_text()):
        for atteso in (
            "GOOGLE_AUTH_FAILED", "HTTP 401", "WIF/OIDC", "external_account", "preproduction",
            "GCP_PROJECT_ID", "GCP_WORKLOAD_IDENTITY_PROVIDER", "GCP_SERVICE_ACCOUNT",
            "id-token: write", "roles/iam.workloadIdentityUser",
        ):
            assert atteso in testo
        for vietato in (
            "token.json", "auth_setup.py", "google_token_json", "scadut", "dato-riservato",
        ):
            assert vietato not in testo.lower()


def test_guasto_monitoraggio_non_nasconde_il_rifiuto_smtp(monkeypatch, tmp_path, capsys):
    from reminder_certificati.monitoring import ErroreMonitoraggio

    _, server, riepilogo = _produzione_simulata(monkeypatch, tmp_path)
    server.login.side_effect = smtplib.SMTPAuthenticationError(535, b"testo-riservato")

    def fallisce(self, anomalia):
        raise ErroreMonitoraggio("nome-riservato")

    monkeypatch.setattr(AnomalieMemoria, "registra", fallisce)
    assert runtime_cli.main() == 2
    for output in (capsys.readouterr().out, riepilogo.read_text()):
        assert "SMTP_AUTH_FAILED" in output
        assert "GOOGLE_SHEETS_ERROR" in output and "monitoraggio" in output
        assert "riservato" not in output


def test_config_senza_credenziali_non_verifica_anonimamente(monkeypatch, tmp_path):
    _, server, riepilogo = _produzione_simulata(monkeypatch, tmp_path)
    monkeypatch.delenv("SMTP_USERNAME")
    monkeypatch.delenv("SMTP_PASSWORD")
    assert runtime_cli.main() == 2
    assert "SMTP_CONFIGURATION_ERROR" in riepilogo.read_text()
    assert server.mock_calls == []


def test_riepilogo_non_scrivibile_usa_il_log_e_fallisce(monkeypatch, tmp_path, capsys):
    _, server, _ = _produzione_simulata(monkeypatch, tmp_path, numero=0)
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path))
    assert runtime_cli.main() == 2
    server.send_message.assert_not_called()
    log = capsys.readouterr()
    assert "ACTIONS_SUMMARY_ERROR" in log.out
    assert str(tmp_path) not in log.out + log.err


def test_controllo_e_prova_non_eseguono_la_verifica_produttiva(monkeypatch, tmp_path):
    _, server, _ = _produzione_simulata(monkeypatch, tmp_path)
    monkeypatch.setattr(runtime_cli, "esegui_preflight", lambda ambiente: 0)
    monkeypatch.setattr(runtime_cli, "_review_registry", lambda **kwargs: 0)
    monkeypatch.setattr(sys, "argv", ["reminder-certificati", "check", "--today", "2026-07-20"])
    assert runtime_cli.main() == 0
    assert server.mock_calls == []
    monkeypatch.setattr(sys, "argv", ["reminder-certificati", "test-smtp", "--today", "2026-07-20"])
    assert runtime_cli.main() == 0
    server.login.assert_called_once()
    server.send_message.assert_called_once()
    assert server.send_message.call_args.kwargs["to_addrs"] == ["override@example.invalid"]


def test_entry_point_propaga_l_errore_google_senza_credenziali(tmp_path):
    import subprocess
    from pathlib import Path

    riepilogo = tmp_path / "riepilogo.md"
    completato = subprocess.run(
        [str(Path(sys.executable).with_name("reminder-certificati")), "produzione"],
        env={
            "OPERATIVO_SPREADSHEET_ID": "source-sintetico",
            "ADMIN_SPREADSHEET_ID": "admin-sintetico",
            "GITHUB_ACTIONS": "true",
            "GITHUB_STEP_SUMMARY": str(riepilogo),
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert completato.returncode == 2
    assert "::error title=Google" in completato.stdout
    assert "GOOGLE_AUTH_FAILED" in riepilogo.read_text()
    assert "source-sintetico" not in completato.stdout + completato.stderr


def test_actions_conserva_tutte_le_cause_anche_se_entrambe_le_scritture_falliscono(
    monkeypatch,
    tmp_path,
    capsys,
):
    from reminder_certificati.monitoring import ErroreMonitoraggio

    componenti, server, riepilogo = _produzione_simulata(monkeypatch, tmp_path)
    server.send_message.side_effect = smtplib.SMTPServerDisconnected("dettaglio-riservato")

    def registro_indisponibile(self, **kwargs):
        raise OSError("dettaglio-riservato")

    def anomalie_indisponibili(self, anomalia):
        raise ErroreMonitoraggio("dettaglio-riservato")

    monkeypatch.setattr(TrasportoNotificheMemoria, "aggiorna_riga", registro_indisponibile)
    monkeypatch.setattr(AnomalieMemoria, "registra", anomalie_indisponibili)
    assert runtime_cli.main() != 0
    for output in (capsys.readouterr().out, riepilogo.read_text()):
        for codice in ("SMTP_OUTCOME_UNCERTAIN", "REGISTRY_ERROR", "GOOGLE_SHEETS_ERROR"):
            assert output.count(codice) == 1
        assert "dettaglio-riservato" not in output
    (riga,) = componenti.archivio_notifiche.ricarica()
    assert riga.stato is StatoNotifica.SENDING
    server.send_message.assert_called_once()
