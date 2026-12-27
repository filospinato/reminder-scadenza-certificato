"""Diagnostica pubblicabile. I testi provengono dal programma, mai dal server."""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass, replace
from pathlib import Path

from .google_credentials_guard import ErroreCredenzialiGoogle


@dataclass(frozen=True, slots=True)
class Diagnostica:
    codice: str
    componente: str
    titolo: str
    azione: str
    ambito: str = "servizio"
    natura: str = ""
    fase: str = ""
    smtp: int | None = None
    http: int | None = None

    @property
    def riferimento(self) -> str:
        parti = [self.codice, self.ambito, self.natura, self.fase]
        if self.smtp is not None:
            parti.append(f"SMTP {self.smtp}")
        if self.http is not None:
            parti.append(f"HTTP {self.http}")
        return " · ".join(filter(None, parti))

    @property
    def intestazione(self) -> str:
        codice = f" ({self.smtp})" if self.smtp is not None else ""
        return f"{self.componente} — {self.titolo}{codice}"


SMTP_AUTH_FAILED = Diagnostica(
    "SMTP_AUTH_FAILED",
    "SMTP",
    "Autenticazione rifiutata",
    "Verificare la casella istituzionale e il repository secret REMINDER_SMTP_PASSWORD.",
)
SMTP_PASSWORD_EXPIRED = Diagnostica(
    "SMTP_PASSWORD_EXPIRED",
    "SMTP",
    "Cambio password richiesto dal server",
    "Cambiare la password della casella e aggiornare il repository secret REMINDER_SMTP_PASSWORD.",
)
SMTP_RECIPIENT_REFUSED = Diagnostica(
    "SMTP_RECIPIENT_REFUSED",
    "SMTP",
    "Destinatario rifiutato",
    "Controllare la riga indicata in ANOMALIE. Per la prova SMTP verificare DESTINATARIO_OVERRIDE.",
    "singola notifica",
)
SMTP_SENDER_REFUSED = Diagnostica(
    "SMTP_SENDER_REFUSED",
    "SMTP",
    "Mittente rifiutato",
    "Verificare SMTP_USERNAME e i permessi di invio del mittente sul server.",
)
SMTP_CONTENT_REFUSED = Diagnostica(
    "SMTP_CONTENT_REFUSED",
    "SMTP",
    "Contenuto rifiutato",
    "Verificare il modello del messaggio e le regole del server sul contenuto.",
    "singola notifica",
)
SMTP_CONNECTION_FAILED = Diagnostica(
    "SMTP_CONNECTION_FAILED",
    "SMTP",
    "Connessione non disponibile",
    "Verificare raggiungibilità, SMTP_HOST, SMTP_PORT e disponibilità del server.",
)
SMTP_TLS_FAILED = Diagnostica(
    "SMTP_TLS_FAILED",
    "SMTP",
    "Negoziazione TLS fallita",
    "Verificare certificato, catena di fiducia, porta e modalità SMTP_SECURITY.",
)
SMTP_CONFIGURATION_ERROR = Diagnostica(
    "SMTP_CONFIGURATION_ERROR",
    "SMTP",
    "Configurazione SMTP non valida",
    "Verificare le Variables SMTP e la presenza del repository secret REMINDER_SMTP_PASSWORD.",
)
SMTP_OUTCOME_UNCERTAIN = Diagnostica(
    "SMTP_OUTCOME_UNCERTAIN",
    "SMTP",
    "Consegna da verificare",
    "Confrontare NOTIFICHE con il log del server SMTP prima di decidere un eventuale reinvio.",
    "singola notifica",
    "incerto",
    "consegna",
)
GOOGLE_AUTH_FAILED = Diagnostica(
    "GOOGLE_AUTH_FAILED",
    "Google",
    "Autenticazione Google fallita",
    "Verificare WIF/OIDC e le credenziali temporanee external_account. "
    "Controllare GCP_PROJECT_ID, GCP_WORKLOAD_IDENTITY_PROVIDER e GCP_SERVICE_ACCOUNT "
    "nell'Environment preproduction, il permesso id-token: write e il binding "
    "roles/iam.workloadIdentityUser sul service account.",
)
GOOGLE_SHEETS_ERROR = Diagnostica(
    "GOOGLE_SHEETS_ERROR",
    "Google Sheets",
    "Foglio non accessibile o non conforme",
    "Controllare condivisioni, configurazione e intestazioni con setup-preview e check.",
)
REGISTRY_ERROR = Diagnostica(
    "REGISTRY_ERROR",
    "Registro",
    "Operazione su NOTIFICHE fallita",
    "Verificare accesso e stati in NOTIFICHE. Per SENDING, confrontare il log SMTP prima di un reinvio.",
)
REGISTRY_REVIEW = Diagnostica(
    "REGISTRY_REVIEW",
    "Registro",
    "Notifiche da verificare",
    "Controllare gli stati segnalati in NOTIFICHE e confrontare gli esiti incerti con il log SMTP.",
    "notifiche registrate",
)
DATI_NON_VALIDI = Diagnostica(
    "DATI_NON_VALIDI",
    "OPERATIVO",
    "Dati del candidato non validi",
    "Correggere il campo della riga indicata in ANOMALIE.",
    "singola notifica",
)
MESSAGGIO_NON_COMPONIBILE = Diagnostica(
    "MESSAGGIO_NON_COMPONIBILE",
    "Email",
    "Preparazione del messaggio fallita",
    "Verificare modello in CONFIG e dati della riga indicata in ANOMALIE.",
    "singola notifica",
)
TEST_SMTP_NON_ESEGUITO = Diagnostica(
    "TEST_SMTP_NON_ESEGUITO",
    "SMTP",
    "Nessun candidato prenotabile per la prova",
    "Verificare finestra di preavviso e registro delle notifiche di test.",
)
RUNTIME_ERROR = Diagnostica(
    "RUNTIME_ERROR",
    "Reminder",
    "Esecuzione interrotta",
    "Controllare la configurazione del comando e lo step fallito in Actions.",
)


def diagnostica_google(
    exc: BaseException,
    *,
    fase: str,
    fallback: Diagnostica = GOOGLE_SHEETS_ERROR,
) -> Diagnostica:
    # Il bootstrap WIF e gli usi senza Google non richiedono gli extra Python.
    try:
        from google.auth.exceptions import DefaultCredentialsError, OAuthError, RefreshError

        errori_auth = (ErroreCredenzialiGoogle, DefaultCredentialsError, OAuthError, RefreshError)
    except ImportError:
        errori_auth = (ErroreCredenzialiGoogle,)

    causa: BaseException | None = exc
    http = None
    while causa is not None:
        status = getattr(getattr(causa, "resp", None), "status", None)
        if isinstance(status, int) and 400 <= status < 600:
            http = int(status)
        if isinstance(causa, errori_auth) or http == 401:
            return replace(GOOGLE_AUTH_FAILED, fase=fase, http=http)
        causa = causa.__cause__
    if http is not None and fallback is RUNTIME_ERROR:
        fallback = GOOGLE_SHEETS_ERROR
    temporaneo = http in (408, 429) or (http is not None and http >= 500)
    if temporaneo and fallback.componente == GOOGLE_SHEETS_ERROR.componente:
        azione = (
            "Verificare la frequenza delle richieste e le quote di Google Sheets."
            if http == 429
            else "Verificare la disponibilità di Google Sheets."
        )
        fallback = replace(
            fallback,
            titolo=(
                "Errore temporaneo di Google Sheets"
                if fallback is GOOGLE_SHEETS_ERROR else fallback.titolo
            ),
            azione=f"{azione} Attendere e ripetere il controllo senza invio con check.",
        )
    return replace(fallback, fase=fase, http=http, natura="temporaneo" if temporaneo else "")


def scrivi_riepilogo(markdown: str) -> bool:
    percorso = os.environ.get("GITHUB_STEP_SUMMARY")
    if os.environ.get("GITHUB_ACTIONS") == "true" and percorso:
        try:
            with Path(percorso).open("a", encoding="utf-8") as file:
                file.write(markdown + "\n\n")
        except OSError:
            print(
                "::error title=GitHub Actions — Riepilogo non scrivibile::"
                "ACTIONS_SUMMARY_ERROR · servizio. Consultare le annotazioni e il log del job."
            )
            return False
    return True


def pubblica(diagnostica: Diagnostica) -> None:
    titolo = diagnostica.intestazione
    testo = f"{diagnostica.riferimento}. {diagnostica.azione}"
    if os.environ.get("GITHUB_ACTIONS") == "true":
        titolo_action = _escape_action(titolo).replace(",", "%2C").replace(":", "%3A")
        print(f"::error title={titolo_action}::{_escape_action(testo)}", flush=True)
        scrivi_riepilogo(f"### {titolo}\n\n{diagnostica.riferimento}\n\n{diagnostica.azione}")
    else:
        print(f"{titolo} — {testo}", file=sys.stderr)


def _escape_action(testo: str) -> str:
    return testo.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
