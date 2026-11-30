"""Orchestrazione completa, aggregata e sicura del ciclo reminder."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import date, datetime, timezone
from enum import StrEnum
from typing import Callable, Protocol

from .candidate_selection import seleziona_candidati
from .data_sources import SorgenteDati, leggi_e_valida
from .diagnostics import (
    DATI_NON_VALIDI,
    MESSAGGIO_NON_COMPONIBILE,
    REGISTRY_ERROR,
    TEST_SMTP_NON_ESEGUITO,
    Diagnostica,
    diagnostica_google,
    pubblica,
)
from .email_templates import ErroreTemplate, MessaggioEmail, componi_email
from .models import CandidatoNotifica
from .monitoring import (
    AnomaliaRuntime,
    ArchivioAnomalie,
    ArchivioDashboard,
    MetricheEsecuzione,
    SeveritaAnomalia,
)
from .runtime_config import ConfigurazioneRuntime
from .smtp_transport import (
    ErroreSmtp,
    ErroreSmtpRetryable,
    EsitoSmtpIncerto,
    TrasportoEmail,
)
from .validation import MappaturaColonne, PoliticaStato


class ModalitaEsecuzione(StrEnum):
    DRY_RUN = "DRY_RUN"
    TEST_SMTP = "TEST_SMTP"
    PRODUZIONE = "PRODUZIONE"


class ErroreOrchestrazione(RuntimeError):
    """L'esecuzione non può proseguire senza rischi."""


@dataclass(slots=True)
class EsitoEsecuzione:
    modalita: ModalitaEsecuzione
    stato: str
    righe_lette: int = 0
    righe_valide: int = 0
    anomalie: int = 0
    candidati: int = 0
    notifiche_gia_presenti: int = 0
    messaggi_composti: int = 0
    invii_tentati: int = 0
    invii_riusciti: int = 0
    invii_falliti: int = 0
    esiti_incerti: int = 0
    preflight_smtp: str = "non eseguita"
    diagnostiche: list[Diagnostica] = field(default_factory=list)

    def segnala(self, diagnostica: Diagnostica) -> None:
        if diagnostica not in self.diagnostiche:
            pubblica(diagnostica)
            self.diagnostiche.append(diagnostica)


class RegistroNotifichePersistente(Protocol):
    def puo_prenotare(self, notification_id: str) -> bool: ...
    def prenota(self, candidato: CandidatoNotifica, *, ora: datetime | None = None): ...
    def segna_inviata(
        self,
        candidato: CandidatoNotifica,
        *,
        message_id: str,
        ora: datetime | None = None,
    ): ...
    def segna_errore_retryable(
        self, candidato: CandidatoNotifica, *, errore: str, ora: datetime | None = None
    ): ...
    def segna_servizio_non_disponibile(
        self, candidato: CandidatoNotifica, *, errore: str, ora: datetime | None = None
    ): ...
    def segna_errore_permanente(
        self, candidato: CandidatoNotifica, *, errore: str, ora: datetime | None = None
    ): ...
    def segna_esito_incerto(
        self, candidato: CandidatoNotifica, *, errore: str, ora: datetime | None = None
    ): ...


@dataclass(frozen=True, slots=True)
class OrchestratoreReminder:
    sorgente: SorgenteDati
    configurazione: ConfigurazioneRuntime
    dashboard: ArchivioDashboard
    anomalie: ArchivioAnomalie
    versione_app: str
    registro: RegistroNotifichePersistente | None = None
    trasporto_email: TrasportoEmail | None = None
    mappatura: MappaturaColonne = MappaturaColonne()
    politica_stato: PoliticaStato = PoliticaStato()

    def esegui(
        self,
        *,
        oggi: date,
        modalita: ModalitaEsecuzione = ModalitaEsecuzione.DRY_RUN,
        consenso_esterno_invio: bool = False,
        ora: datetime | None = None,
        crea_trasporto: Callable[[], TrasportoEmail] | None = None,
    ) -> EsitoEsecuzione:
        istante = _utc(ora or datetime.now(timezone.utc))
        if not self.versione_app.strip():
            raise ErroreOrchestrazione("versione_app mancante")
        esito = EsitoEsecuzione(modalita, "OK")
        if modalita is ModalitaEsecuzione.PRODUZIONE and not self.configurazione.automazione_attiva:
            esito.stato = "DISATTIVATO"
            return self._concludi(esito, istante)

        self._valida_modalita(modalita, consenso_esterno_invio)
        trasporto = self.trasporto_email
        if modalita is not ModalitaEsecuzione.DRY_RUN:
            try:
                if crea_trasporto is not None:
                    trasporto = crea_trasporto()
                if trasporto is None or self.registro is None:
                    raise ErroreOrchestrazione("registro e trasporto email obbligatori per l'invio")
                if modalita is ModalitaEsecuzione.PRODUZIONE:
                    esito.preflight_smtp = "fallita"
                    trasporto.verifica_autenticazione()
                    esito.preflight_smtp = "riuscita"
            except ErroreSmtp as exc:
                esito.stato = "ERRORE"
                self._anomalia(esito, exc.diagnostica, istante)
                return self._concludi(esito, istante)

        try:
            validazione = leggi_e_valida(
                self.sorgente,
                mappatura=self.mappatura,
                politica_stato=self.politica_stato,
            )
        except Exception as exc:
            esito.stato = "ERRORE"
            self._anomalia(esito, diagnostica_google(exc, fase="lettura Operativo"), istante)
            return self._concludi(esito, istante)

        selezione = seleziona_candidati(
            validazione.arbitri,
            oggi=oggi,
            giorni_preavviso=self.configurazione.giorni_preavviso,
            mappatura=self.mappatura,
        )
        esito.righe_lette = validazione.righe_totali
        esito.righe_valide = len(validazione.arbitri)
        esito.candidati = len(selezione.candidati)
        for anomalia in (*validazione.anomalie, *selezione.anomalie):
            self._anomalia(
                esito,
                replace(DATI_NON_VALIDI, codice=anomalia.codice.value),
                istante,
                riga=anomalia.numero_riga,
                campo=anomalia.campo,
                severita=SeveritaAnomalia.WARNING,
            )

        limite = (
            1
            if modalita is ModalitaEsecuzione.TEST_SMTP
            else self.configurazione.limite_invii_per_esecuzione
        )
        selezionati = 0
        for candidato in selezione.candidati:
            if modalita is ModalitaEsecuzione.TEST_SMTP:
                assert self.configurazione.destinatario_override is not None
                candidato = _candidato_test(candidato, self.configurazione.destinatario_override)

            if self.registro is not None:
                try:
                    prenotabile = self.registro.puo_prenotare(candidato.notification_id)
                except Exception as exc:
                    self._errore_registro(esito, exc, "lettura", istante)
                    break
                if not prenotabile:
                    esito.notifiche_gia_presenti += 1
                    continue

            if selezionati >= limite:
                break
            selezionati += 1
            try:
                messaggio = componi_email(candidato, self.configurazione.email)
                esito.messaggi_composti += 1
            except ErroreTemplate:
                esito.invii_falliti += 1
                self._anomalia(
                    esito,
                    MESSAGGIO_NON_COMPONIBILE,
                    istante,
                    riga=candidato.arbitro.numero_riga_sorgente,
                )
                continue

            if modalita is ModalitaEsecuzione.DRY_RUN:
                continue
            assert self.registro is not None and trasporto is not None
            try:
                self.registro.prenota(candidato, ora=istante)
            except Exception as exc:
                self._errore_registro(esito, exc, "prenotazione", istante)
                break
            self._invia_prenotata(esito, candidato, messaggio, trasporto, istante)
            if esito.stato == "ERRORE":
                break

        if modalita is ModalitaEsecuzione.TEST_SMTP and not selezionati and esito.stato != "ERRORE":
            self._anomalia(
                esito, TEST_SMTP_NON_ESEGUITO, istante, severita=SeveritaAnomalia.WARNING
            )
        return self._concludi(esito, istante)

    def _invia_prenotata(
        self,
        esito: EsitoEsecuzione,
        candidato: CandidatoNotifica,
        messaggio: MessaggioEmail,
        trasporto: TrasportoEmail,
        istante: datetime,
    ) -> None:
        assert self.registro is not None
        esito.invii_tentati += 1
        try:
            conferma = trasporto.invia(messaggio)
        except ErroreSmtp as exc:
            errore = exc
        except Exception:
            errore = EsitoSmtpIncerto()
        else:
            try:
                self.registro.segna_inviata(candidato, message_id=conferma.message_id, ora=istante)
                esito.invii_riusciti += 1
            except Exception as exc:
                # La consegna è avvenuta. Una scrittura senza conferma può essere già persistita.
                esito.esiti_incerti += 1
                self._errore_registro(esito, exc, "conferma invio", istante)
            return

        d = errore.diagnostica
        servizio = d.ambito == "servizio"
        if isinstance(errore, EsitoSmtpIncerto):
            transizione = self.registro.segna_esito_incerto
        elif servizio:
            esito.stato = "ERRORE"
            transizione = self.registro.segna_servizio_non_disponibile
        elif isinstance(errore, ErroreSmtpRetryable):
            transizione = self.registro.segna_errore_retryable
        else:
            transizione = self.registro.segna_errore_permanente
        riga = None if servizio else candidato.arbitro.numero_riga_sorgente
        try:
            transizione(candidato, errore=d.riferimento, ora=istante)
        except Exception as exc:
            esito.esiti_incerti += 1
            # Rendere visibili entrambe le cause prima di una nuova scrittura su Sheets.
            esito.segnala(d)
            self._errore_registro(esito, exc, "registrazione esito", istante)
            self._anomalia(esito, d, istante, riga=riga)
            return
        if isinstance(errore, EsitoSmtpIncerto):
            esito.esiti_incerti += 1
        else:
            esito.invii_falliti += 1
        self._anomalia(esito, d, istante, riga=riga)

    def _errore_registro(
        self,
        esito: EsitoEsecuzione,
        exc: Exception,
        fase: str,
        istante: datetime,
    ) -> None:
        esito.stato = "ERRORE"
        self._anomalia(esito, diagnostica_google(exc, fase=fase, fallback=REGISTRY_ERROR), istante)

    def _valida_modalita(
        self,
        modalita: ModalitaEsecuzione,
        consenso_esterno: bool,
    ) -> None:
        if modalita is ModalitaEsecuzione.DRY_RUN:
            return
        if not consenso_esterno:
            raise ErroreOrchestrazione(
                "il comando deve autorizzare esplicitamente la modalità di invio"
            )
        if modalita is ModalitaEsecuzione.TEST_SMTP:
            if self.configurazione.destinatario_override is None:
                raise ErroreOrchestrazione("DESTINATARIO_OVERRIDE mancante")
            return
        if not self.configurazione.invio_reale_consentito(consenso_esterno=consenso_esterno):
            raise ErroreOrchestrazione("INVIO_AUTOMATICO_ATTIVO deve essere true per la produzione")

    def _anomalia(
        self,
        esito: EsitoEsecuzione,
        d: Diagnostica,
        istante: datetime,
        *,
        riga: int | None = None,
        campo: str | None = None,
        severita: SeveritaAnomalia | None = None,
    ) -> None:
        # Pubblicare prima della scrittura: Actions resta consultabile anche se Sheets fallisce.
        esito.segnala(d)
        esito.anomalie += 1
        critica = d.ambito == "servizio" or d.natura == "incerto"
        # Il testo delle anomalie di campo fa parte della chiave delle righe già aperte.
        messaggio = f"anomalia dati nel campo {campo}" if campo else f"{d.riferimento}. {d.azione}"
        self.anomalie.registra(
            AnomaliaRuntime.crea(
                severita=severita
                or (SeveritaAnomalia.CRITICAL if critica else SeveritaAnomalia.ERROR),
                origine=d.componente,
                codice=d.codice,
                messaggio=messaggio,
                versione_app=self.versione_app,
                riga_sorgente=riga,
                campo=campo,
                rilevata_il=istante,
            )
        )

    def _concludi(self, esito: EsitoEsecuzione, istante: datetime) -> EsitoEsecuzione:
        if esito.esiti_incerti:
            esito.stato = "REVISIONE_RICHIESTA"
        elif esito.stato == "OK":
            if esito.anomalie:
                esito.stato = "ATTENZIONE"
            elif esito.modalita is ModalitaEsecuzione.DRY_RUN:
                esito.stato = "DRY_RUN_OK"
        principale = max(
            esito.diagnostiche,
            key=lambda d: (d.ambito == "servizio", d.natura == "incerto"),
            default=None,
        )
        self.dashboard.aggiorna(
            MetricheEsecuzione(
                stato_sistema=esito.stato,
                ultima_esecuzione=istante,
                heartbeat=istante,
                righe_lette=esito.righe_lette,
                righe_valide=esito.righe_valide,
                candidati=esito.candidati,
                notifiche_gia_presenti=esito.notifiche_gia_presenti,
                invii_tentati=esito.invii_tentati,
                invii_riusciti=esito.invii_riusciti,
                invii_falliti=esito.invii_falliti,
                esiti_incerti=esito.esiti_incerti,
                anomalie=esito.anomalie,
                automazione_attiva=self.configurazione.automazione_attiva,
                versione_app=self.versione_app,
                codice_errore=principale.codice if principale else "",
                dettaglio_errore=principale.riferimento if principale else "",
            )
        )

        return esito


def _candidato_test(
    candidato: CandidatoNotifica,
    destinatario_override: str,
) -> CandidatoNotifica:
    tipo = f"TEST_{candidato.tipo}"
    arbitro_test = replace(
        candidato.arbitro,
        email=destinatario_override.strip(),
    )
    return replace(
        candidato,
        arbitro=arbitro_test,
        tipo=tipo,
        notification_id="|".join(
            (
                candidato.arbitro.id_arbitro.strip(),
                candidato.arbitro.scadenza_certificato.isoformat(),
                tipo,
            )
        ),
    )


def _utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("ora deve includere il fuso orario")
    return value.astimezone(timezone.utc)
