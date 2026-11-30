"""Trasporto SMTP individuale per MDaemon, configurabile ma non attivo.

Usa esclusivamente la libreria standard. Non salva copie nella Posta inviata:
consegna il messaggio direttamente al server SMTP. Le credenziali vengono lette
solo dall'ambiente del processo e non sono mai incluse negli errori.
"""

from __future__ import annotations

import re
import smtplib
import ssl
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field, replace
from email.headerregistry import Address
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from typing import Callable, Mapping, Protocol

from .diagnostics import (
    MESSAGGIO_NON_COMPONIBILE,
    SMTP_AUTH_FAILED,
    SMTP_CONFIGURATION_ERROR,
    SMTP_CONNECTION_FAILED,
    SMTP_CONTENT_REFUSED,
    SMTP_OUTCOME_UNCERTAIN,
    SMTP_PASSWORD_EXPIRED,
    SMTP_RECIPIENT_REFUSED,
    SMTP_SENDER_REFUSED,
    SMTP_TLS_FAILED,
    Diagnostica,
)
from .email_templates import MessaggioEmail
from .validation import email_valida


class ErroreSmtp(RuntimeError):
    """La diagnostica pubblica è indipendente dal testo dell'eccezione."""

    natura = ""
    categoria = MESSAGGIO_NON_COMPONIBILE

    def __init__(
        self,
        messaggio: str = "",
        *,
        diagnosi: Diagnostica | None = None,
        fase: str = "",
        smtp: int | None = None,
    ) -> None:
        base = diagnosi or self.categoria
        self.diagnostica = replace(
            base,
            natura=self.natura,
            fase=fase or base.fase,
            smtp=smtp,
        )
        super().__init__(messaggio or self.diagnostica.intestazione)


class ErroreSmtpRetryable(ErroreSmtp):
    natura = "temporaneo"


class ErroreSmtpPermanente(ErroreSmtp):
    natura = "permanente"


class ErroreConfigurazioneSmtp(ErroreSmtpPermanente):
    categoria = replace(SMTP_CONFIGURATION_ERROR, fase="configurazione")


class EsitoSmtpIncerto(ErroreSmtp):
    natura = "incerto"
    categoria = SMTP_OUTCOME_UNCERTAIN


_CID_RE = re.compile(r"^[A-Za-z0-9._-]+$")


@dataclass(frozen=True, slots=True)
class ConfigurazioneSmtp:
    host: str
    porta: int
    mittente: str
    username: str | None = None
    password: str | None = field(default=None, repr=False)
    sicurezza: str = "STARTTLS"
    timeout_secondi: float = 20.0
    reply_to: str | None = None
    nome_mittente: str = "CIA Lazio"

    @classmethod
    def da_ambiente(cls, ambiente: Mapping[str, str]) -> "ConfigurazioneSmtp":
        host = ambiente.get("SMTP_HOST", "").strip()
        mittente = ambiente.get("SMTP_FROM", "").strip()
        if not host:
            raise ErroreConfigurazioneSmtp("SMTP_HOST mancante")
        if not email_valida(mittente):
            raise ErroreConfigurazioneSmtp("SMTP_FROM mancante o non valido")
        try:
            porta = int(ambiente.get("SMTP_PORT", "587"))
        except ValueError as exc:
            raise ErroreConfigurazioneSmtp("SMTP_PORT non valido") from exc
        if not 1 <= porta <= 65535:
            raise ErroreConfigurazioneSmtp("SMTP_PORT fuori intervallo")
        sicurezza = ambiente.get("SMTP_SECURITY", "STARTTLS").strip().upper()
        if sicurezza not in {"STARTTLS", "SSL", "PLAIN"}:
            raise ErroreConfigurazioneSmtp("SMTP_SECURITY deve essere STARTTLS, SSL o PLAIN")
        if sicurezza == "PLAIN" and ambiente.get("ALLOW_PLAIN_SMTP", "").casefold() != "true":
            raise ErroreConfigurazioneSmtp("SMTP PLAIN richiede ALLOW_PLAIN_SMTP=true")
        try:
            timeout = float(ambiente.get("SMTP_TIMEOUT_SECONDS", "20"))
        except ValueError as exc:
            raise ErroreConfigurazioneSmtp("SMTP_TIMEOUT_SECONDS non valido") from exc
        if not 1 <= timeout <= 120:
            raise ErroreConfigurazioneSmtp("SMTP_TIMEOUT_SECONDS deve essere compreso tra 1 e 120")
        username = ambiente.get("SMTP_USERNAME", "").strip() or None
        password = ambiente.get("SMTP_PASSWORD", "") or None
        if bool(username) != bool(password):
            raise ErroreConfigurazioneSmtp(
                "SMTP_USERNAME e SMTP_PASSWORD devono essere entrambi presenti o assenti"
            )
        reply_to = ambiente.get("SMTP_REPLY_TO", "").strip() or None
        if reply_to is not None and not email_valida(reply_to):
            raise ErroreConfigurazioneSmtp("SMTP_REPLY_TO non valido")
        nome_mittente = ambiente.get("SMTP_FROM_NAME", "CIA Lazio").strip() or "CIA Lazio"
        if "\r" in nome_mittente or "\n" in nome_mittente:
            raise ErroreConfigurazioneSmtp("SMTP_FROM_NAME contiene ritorni a capo")
        return cls(
            host=host,
            porta=porta,
            mittente=mittente,
            username=username,
            password=password,
            sicurezza=sicurezza,
            timeout_secondi=timeout,
            reply_to=reply_to,
            nome_mittente=nome_mittente,
        )


@dataclass(frozen=True, slots=True)
class EsitoInvio:
    message_id: str
    destinatario: str


class TrasportoEmail(Protocol):
    def verifica_autenticazione(self) -> None: ...

    def invia(self, messaggio: MessaggioEmail) -> EsitoInvio:
        """Invia un singolo messaggio individuale."""


@dataclass(slots=True)
class TrasportoEmailMemoria:
    """Fake che conserva solo messaggi sintetici forniti dai test."""

    inviati: list[MessaggioEmail] = field(default_factory=list)
    errore: Exception | None = None

    def verifica_autenticazione(self) -> None:
        pass

    def invia(self, messaggio: MessaggioEmail) -> EsitoInvio:
        if self.errore is not None:
            raise self.errore
        self.inviati.append(messaggio)
        return EsitoInvio(
            message_id=f"<synthetic-{len(self.inviati)}@example.invalid>",
            destinatario=messaggio.destinatario,
        )


@dataclass(frozen=True, slots=True)
class TrasportoSmtpMdaemon:
    configurazione: ConfigurazioneSmtp
    smtp_factory: Callable[..., smtplib.SMTP] = smtplib.SMTP
    smtp_ssl_factory: Callable[..., smtplib.SMTP_SSL] = smtplib.SMTP_SSL

    def verifica_autenticazione(self) -> None:
        if not self.configurazione.username or not self.configurazione.password:
            raise ErroreConfigurazioneSmtp("credenziali mancanti per AUTH")
        with self._sessione():
            pass

    def invia(self, messaggio: MessaggioEmail) -> EsitoInvio:
        if not email_valida(messaggio.destinatario):
            raise ErroreSmtpPermanente(diagnosi=SMTP_RECIPIENT_REFUSED, fase="indirizzamento")
        try:
            email = costruisci_mime(messaggio, self.configurazione)
        except ErroreSmtp:
            raise
        except (TypeError, ValueError, OSError) as exc:
            raise ErroreSmtpPermanente(
                f"costruzione MIME non riuscita: {type(exc).__name__}"
            ) from exc

        with self._sessione() as connessione:
            rifiutati = connessione.send_message(
                email,
                from_addr=self.configurazione.mittente,
                to_addrs=[messaggio.destinatario],
            )
            if rifiutati:
                raise smtplib.SMTPRecipientsRefused(rifiutati)
        return EsitoInvio(message_id=str(email["Message-ID"]), destinatario=messaggio.destinatario)

    @contextmanager
    def _sessione(self) -> Iterator[smtplib.SMTP]:
        connessione = None
        fase = "connessione"
        config = self.configurazione
        try:
            if config.sicurezza == "SSL":
                connessione = self.smtp_ssl_factory(
                    config.host,
                    config.porta,
                    timeout=config.timeout_secondi,
                    context=ssl.create_default_context(),
                )
            else:
                connessione = self.smtp_factory(
                    config.host, config.porta, timeout=config.timeout_secondi
                )
            fase = "saluto"
            connessione.ehlo_or_helo_if_needed()
            if config.sicurezza == "STARTTLS":
                fase = "STARTTLS"
                connessione.starttls(context=ssl.create_default_context())
                fase = "saluto"
                connessione.ehlo_or_helo_if_needed()
            if config.username is not None:
                fase = "AUTH"
                connessione.login(config.username, config.password or "")
            fase = "consegna"
            yield connessione
        except Exception as exc:
            # SMTPException deriva da OSError. Non propagare risposte o destinatari.
            raise _classifica_smtp(exc, fase) from None
        finally:
            if connessione is not None:
                try:
                    connessione.quit()
                except Exception:
                    # La risposta a DATA determina l'esito, non quella a QUIT.
                    with suppress(OSError):
                        connessione.close()


# Solo indicazioni esplicite nella risposta di autenticazione, mai il solo 535.
_CAMBIO_PASSWORD = re.compile(
    rb"\b(?:password (?:has (?:been )?|is )?expired|(?:must|required to) change "
    rb"(?:(?:your|the|their|his|her) )?password|password (?:must be changed|change "
    rb"(?:is )?required)|password scaduta|cambio password obbligatorio)\b",
    re.IGNORECASE,
)


def _password_da_cambiare(risposta: bytes) -> bool:
    for frase in re.split(rb"[.;:\r\n]+", risposta):
        if _CAMBIO_PASSWORD.search(frase) and not re.search(
            rb"\b(?:if|or|may|might|possibly|not|se|oppure|forse|non)\b", frase, re.IGNORECASE
        ):
            return True
    return False


def _classifica_smtp(exc: Exception, fase: str) -> ErroreSmtp:
    risposta = b""
    codice = None
    categoria = SMTP_CONNECTION_FAILED
    if isinstance(exc, smtplib.SMTPRecipientsRefused) and exc.recipients:
        fase, categoria = "RCPT TO", SMTP_RECIPIENT_REFUSED
        # Il trasporto usa una sola casella per busta.
        if len(exc.recipients) != 1:
            return EsitoSmtpIncerto(fase=fase)
        codice, risposta = next(iter(exc.recipients.values()))
    elif isinstance(exc, smtplib.SMTPResponseException):
        codice, risposta = exc.smtp_code, exc.smtp_error
        if isinstance(exc, smtplib.SMTPAuthenticationError):
            fase = "AUTH"
        elif isinstance(exc, smtplib.SMTPSenderRefused):
            fase, categoria = "MAIL FROM", SMTP_SENDER_REFUSED
        elif isinstance(exc, smtplib.SMTPDataError):
            fase, categoria = "DATA", SMTP_CONTENT_REFUSED

    if type(codice) is not int or not 100 <= codice <= 599:
        codice = None
    if isinstance(risposta, str):
        risposta = risposta.encode("utf-8", errors="replace")
    if fase == "DATA" and (codice is None or not 400 <= codice < 600):
        return EsitoSmtpIncerto(fase=fase, smtp=codice)
    if codice == 421:
        categoria = SMTP_CONNECTION_FAILED
    elif fase == "STARTTLS" or (codice == 530 and b"starttls" in risposta.lower()):
        categoria = SMTP_TLS_FAILED
    elif isinstance(exc, ssl.SSLError) and fase != "consegna":
        categoria = SMTP_TLS_FAILED
    elif codice in (530, 535) or (
        fase == "AUTH"
        and isinstance(exc, smtplib.SMTPException)
        and not isinstance(exc, smtplib.SMTPServerDisconnected)
    ):
        categoria = SMTP_PASSWORD_EXPIRED if _password_da_cambiare(risposta) else SMTP_AUTH_FAILED
    elif fase != "consegna" and not isinstance(exc, OSError):
        return ErroreConfigurazioneSmtp(fase=fase)
    elif fase == "consegna":
        # send_message può aver già trasmesso DATA: senza rifiuto esplicito
        # l'accettazione è possibile anche con un errore TLS o un timeout.
        return EsitoSmtpIncerto(fase=fase, smtp=codice)

    permanente = (
        (codice is not None and codice >= 500)
        or isinstance(
            exc, (ssl.SSLCertVerificationError, smtplib.SMTPNotSupportedError, UnicodeError)
        )
        or (codice is None and categoria is SMTP_AUTH_FAILED)
    )
    errore = ErroreSmtpPermanente if permanente else ErroreSmtpRetryable
    return errore(diagnosi=categoria, fase=fase, smtp=codice)


def costruisci_mime(
    messaggio: MessaggioEmail,
    configurazione: ConfigurazioneSmtp,
) -> EmailMessage:
    if "\r" in configurazione.nome_mittente or "\n" in configurazione.nome_mittente:
        raise ErroreSmtpPermanente("nome mittente non valido")
    username, dominio = configurazione.mittente.rsplit("@", 1)
    email = EmailMessage()
    email["Subject"] = messaggio.oggetto
    email["From"] = Address(
        display_name=configurazione.nome_mittente,
        username=username,
        domain=dominio,
    )
    email["To"] = messaggio.destinatario
    email["Date"] = formatdate(localtime=False, usegmt=True)
    email["Message-ID"] = make_msgid(domain=dominio)
    if configurazione.reply_to:
        reply_user, reply_domain = configurazione.reply_to.rsplit("@", 1)
        email["Reply-To"] = Address(username=reply_user, domain=reply_domain)
    email.set_content(messaggio.testo)

    email.add_alternative(messaggio.html, subtype="html")

    html_part = email.get_payload()[-1]
    cid_visti: set[str] = set()
    for risorsa in messaggio.risorse_inline:
        if not _CID_RE.fullmatch(risorsa.cid):
            raise ErroreSmtpPermanente("CID della risorsa inline non valido")
        if risorsa.cid in cid_visti:
            raise ErroreSmtpPermanente("CID della risorsa inline duplicato")
        if not risorsa.maintype or not risorsa.subtype:
            raise ErroreSmtpPermanente("tipo della risorsa inline non valido")
        if not risorsa.filename or "\r" in risorsa.filename or "\n" in risorsa.filename:
            raise ErroreSmtpPermanente("nome della risorsa inline non valido")
        if f"cid:{risorsa.cid}" not in messaggio.html:
            raise ErroreSmtpPermanente("risorsa inline non referenziata nel corpo HTML")
        cid_visti.add(risorsa.cid)
        html_part.add_related(
            risorsa.contenuto,
            maintype=risorsa.maintype,
            subtype=risorsa.subtype,
            cid=f"<{risorsa.cid}>",
            filename=risorsa.filename,
            disposition="inline",
        )
    return email
