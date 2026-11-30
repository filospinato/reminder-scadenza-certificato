import smtplib
import ssl

import pytest

from reminder_certificati.email_templates import MessaggioEmail, RisorsaInline
from reminder_certificati.smtp_transport import (
    ConfigurazioneSmtp,
    ErroreSmtpPermanente,
    ErroreSmtpRetryable,
    EsitoSmtpIncerto,
    TrasportoEmailMemoria,
    TrasportoSmtpMdaemon,
    costruisci_mime,
)


def _messaggio() -> MessaggioEmail:
    return MessaggioEmail(
        destinatario="destinatario@example.invalid",
        oggetto="Certificato medico in scadenza",
        testo="Ciao Anna Maria, ricevi questa mail...",
        html="<p>Ciao Anna Maria, ricevi questa mail...</p>",
    )


def test_configurazione_smtp_richiede_host_e_mittente() -> None:
    with pytest.raises(ErroreSmtpPermanente, match="SMTP_HOST"):
        ConfigurazioneSmtp.da_ambiente({})

    with pytest.raises(ErroreSmtpPermanente, match="SMTP_FROM"):
        ConfigurazioneSmtp.da_ambiente({"SMTP_HOST": "smtp.example.invalid"})


def test_plain_richiede_consenso_esplicito() -> None:
    ambiente = {
        "SMTP_HOST": "smtp.example.invalid",
        "SMTP_FROM": "cia@example.invalid",
        "SMTP_SECURITY": "PLAIN",
    }
    with pytest.raises(ErroreSmtpPermanente, match="ALLOW_PLAIN_SMTP"):
        ConfigurazioneSmtp.da_ambiente(ambiente)


def test_username_e_password_devono_essere_entrambi_presenti() -> None:
    ambiente = {
        "SMTP_HOST": "smtp.example.invalid",
        "SMTP_FROM": "cia@example.invalid",
        "SMTP_USERNAME": "utente",
    }
    with pytest.raises(ErroreSmtpPermanente, match="entrambi"):
        ConfigurazioneSmtp.da_ambiente(ambiente)


def test_nome_mittente_rifiuta_header_injection() -> None:
    base = {
        "SMTP_HOST": "smtp.example.invalid",
        "SMTP_FROM": "cia@example.invalid",
    }
    with pytest.raises(ErroreSmtpPermanente, match="SMTP_FROM_NAME"):
        ConfigurazioneSmtp.da_ambiente(
            {**base, "SMTP_FROM_NAME": "CIA Lazio\nBcc: altro@example.invalid"}
        )


def test_mime_contiene_testo_html_message_id_e_non_crea_copia_sent() -> None:
    config = ConfigurazioneSmtp(
        host="smtp.example.invalid",
        porta=587,
        mittente="cia@example.invalid",
        reply_to="supporto@example.invalid",
    )
    mime = costruisci_mime(_messaggio(), config)

    assert mime["To"] == "destinatario@example.invalid"
    assert mime["Reply-To"] == "supporto@example.invalid"
    assert mime["Message-ID"].startswith("<")
    assert mime.is_multipart()
    assert len(mime.get_payload()) == 2
    assert "Sent" not in mime


def test_fake_restituisce_message_id_sintetico() -> None:
    trasporto = TrasportoEmailMemoria()
    esito = trasporto.invia(_messaggio())

    assert esito.destinatario == "destinatario@example.invalid"
    assert esito.message_id.endswith("@example.invalid>")
    assert len(trasporto.inviati) == 1


def test_risorsa_inline_con_cid_non_valido_viene_rifiutata() -> None:
    messaggio = MessaggioEmail(
        destinatario="destinatario@example.invalid",
        oggetto="Oggetto",
        testo="Testo",
        html='<img src="cid:logo>\r\nBcc">',
        risorse_inline=(RisorsaInline(b"logo", "image", "png", "logo>\r\nBcc", "logo.png"),),
    )
    config = ConfigurazioneSmtp(
        host="smtp.example.invalid",
        porta=587,
        mittente="cia@example.invalid",
    )
    with pytest.raises(ErroreSmtpPermanente, match="CID"):
        costruisci_mime(messaggio, config)


def test_risorsa_inline_allegata_e_referenziata_nel_corpo_html() -> None:
    messaggio = MessaggioEmail(
        destinatario="destinatario@example.invalid",
        oggetto="Oggetto",
        testo="Testo",
        html='<p>Testo</p><img src="cid:fip-lazio-logo">',
        risorse_inline=(
            RisorsaInline(
                b"\x89PNG\r\n\x1a\nsynthetic",
                "image",
                "png",
                "fip-lazio-logo",
                "fip-lazio.png",
            ),
        ),
    )
    config = ConfigurazioneSmtp(
        host="smtp.example.invalid",
        porta=587,
        mittente="cia@example.invalid",
    )

    mime = costruisci_mime(messaggio, config)
    html_parts = [parte for parte in mime.walk() if parte.get_content_type() == "text/html"]
    immagini = [parte for parte in mime.walk() if parte.get_content_maintype() == "image"]

    assert len(html_parts) == 1
    assert 'src="cid:fip-lazio-logo"' in html_parts[0].get_content()
    assert len(immagini) == 1
    assert immagini[0]["Content-ID"] == "<fip-lazio-logo>"
    assert immagini[0].get_content_disposition() == "inline"
    assert immagini[0].get_filename() == "fip-lazio.png"


def test_risorsa_inline_deve_essere_referenziata_nell_html() -> None:
    messaggio = MessaggioEmail(
        destinatario="destinatario@example.invalid",
        oggetto="Oggetto",
        testo="Testo",
        html="<p>Testo</p>",
        risorse_inline=(RisorsaInline(b"logo", "image", "png", "logo", "logo.png"),),
    )
    config = ConfigurazioneSmtp(
        host="smtp.example.invalid",
        porta=587,
        mittente="cia@example.invalid",
    )

    with pytest.raises(ErroreSmtpPermanente, match="non referenziata"):
        costruisci_mime(messaggio, config)


class _SmtpConErrore:
    errore: Exception

    def __init__(self, *args, **kwargs) -> None:
        pass

    def ehlo_or_helo_if_needed(self) -> None:
        pass

    def send_message(self, *args, **kwargs):
        raise self.errore

    def quit(self) -> None:
        pass


def _trasporto_con_errore(errore: Exception) -> TrasportoSmtpMdaemon:
    class SmtpSpecifico(_SmtpConErrore):
        pass

    SmtpSpecifico.errore = errore
    return TrasportoSmtpMdaemon(
        ConfigurazioneSmtp(
            host="smtp.example.invalid",
            porta=25,
            mittente="cia@example.invalid",
            sicurezza="PLAIN",
        ),
        smtp_factory=SmtpSpecifico,
    )


@pytest.mark.parametrize(
    "errore",
    [
        smtplib.SMTPAuthenticationError(454, b"temporary auth failure"),
        smtplib.SMTPSenderRefused(450, b"mailbox busy", "cia@example.invalid"),
        smtplib.SMTPRecipientsRefused({"destinatario@example.invalid": (450, b"mailbox busy")}),
        smtplib.SMTPDataError(451, b"local processing error"),
    ],
)
def test_risposte_smtp_4xx_sono_ritentabili(errore: Exception) -> None:
    with pytest.raises(ErroreSmtpRetryable):
        _trasporto_con_errore(errore).invia(_messaggio())


@pytest.mark.parametrize(
    "errore",
    [
        smtplib.SMTPAuthenticationError(535, b"invalid credentials"),
        smtplib.SMTPSenderRefused(550, b"sender rejected", "cia@example.invalid"),
        smtplib.SMTPRecipientsRefused(
            {"destinatario@example.invalid": (550, b"recipient rejected")}
        ),
        smtplib.SMTPDataError(554, b"message rejected"),
    ],
)
def test_risposte_smtp_5xx_sono_permanenti(errore: Exception) -> None:
    with pytest.raises(ErroreSmtpPermanente):
        _trasporto_con_errore(errore).invia(_messaggio())


def test_password_non_compare_nella_rappresentazione_diagnostica() -> None:
    config = ConfigurazioneSmtp.da_ambiente(
        {
            "SMTP_HOST": "smtp.example.invalid",
            "SMTP_FROM": "reminder@example.invalid",
            "SMTP_USERNAME": "reminder@example.invalid",
            "SMTP_PASSWORD": "password-sintetica-per-test",
        }
    )

    assert config.password == "password-sintetica-per-test"
    assert "password-sintetica-per-test" not in repr(config)
    assert "password=" not in repr(config)


class _Sessione:
    def __init__(self, errore=None, durante=None):
        self.errore = errore
        self.durante = durante
        self.comandi = []

    def _comando(self, nome):
        self.comandi.append(nome)
        if nome == self.durante:
            raise self.errore

    def collega(self, *args, **kwargs):
        self._comando("connessione")
        return self

    def ehlo_or_helo_if_needed(self):
        self._comando("saluto")

    def starttls(self, **kwargs):
        self._comando("STARTTLS")

    def login(self, username, password):
        self._comando("AUTH")

    def send_message(self, *args, **kwargs):
        self._comando("consegna")
        return {}

    def quit(self):
        self._comando("QUIT")

    def close(self):
        self._comando("chiusura")

    def trasporto(self, sicurezza="STARTTLS"):
        config = ConfigurazioneSmtp(
            host="smtp.example.invalid",
            porta=587,
            mittente="smtp@example.invalid",
            username="account-sintetico",
            password="credenziale-sintetica",
            sicurezza=sicurezza,
        )
        return TrasportoSmtpMdaemon(
            config, smtp_factory=self.collega, smtp_ssl_factory=self.collega
        )


@pytest.mark.parametrize("sicurezza", ["STARTTLS", "SSL", "PLAIN"])
def test_verifica_solo_autenticazione(sicurezza):
    sessione = _Sessione()
    sessione.trasporto(sicurezza).verifica_autenticazione()
    attesi = ["connessione", "saluto"]
    if sicurezza == "STARTTLS":
        attesi.extend(["STARTTLS", "saluto"])
    assert sessione.comandi == [*attesi, "AUTH", "QUIT"]


@pytest.mark.parametrize(
    ("fase", "errore", "tipo", "codice", "smtp", "fase_attesa"),
    [
        (
            "AUTH",
            smtplib.SMTPAuthenticationError(454, b"try later"),
            ErroreSmtpRetryable,
            "SMTP_AUTH_FAILED",
            454,
            "AUTH",
        ),
        (
            "AUTH",
            smtplib.SMTPAuthenticationError(535, b"5.7.8 invalid credentials"),
            ErroreSmtpPermanente,
            "SMTP_AUTH_FAILED",
            535,
            "AUTH",
        ),
        (
            "AUTH",
            smtplib.SMTPAuthenticationError(535, b"password has not expired"),
            ErroreSmtpPermanente,
            "SMTP_AUTH_FAILED",
            535,
            "AUTH",
        ),
        (
            "AUTH",
            smtplib.SMTPAuthenticationError(535, b"Account must change password"),
            ErroreSmtpPermanente,
            "SMTP_PASSWORD_EXPIRED",
            535,
            "AUTH",
        ),
        (
            "AUTH",
            smtplib.SMTPAuthenticationError(535, b"Password has expired"),
            ErroreSmtpPermanente,
            "SMTP_PASSWORD_EXPIRED",
            535,
            "AUTH",
        ),
        (
            "AUTH",
            smtplib.SMTPServerDisconnected("persa"),
            ErroreSmtpRetryable,
            "SMTP_CONNECTION_FAILED",
            None,
            "AUTH",
        ),
        (
            "connessione",
            ConnectionRefusedError(),
            ErroreSmtpRetryable,
            "SMTP_CONNECTION_FAILED",
            None,
            "connessione",
        ),
        (
            "connessione",
            smtplib.SMTPConnectError(421, b"later"),
            ErroreSmtpRetryable,
            "SMTP_CONNECTION_FAILED",
            421,
            "connessione",
        ),
        (
            "STARTTLS",
            ssl.SSLCertVerificationError("certificato"),
            ErroreSmtpPermanente,
            "SMTP_TLS_FAILED",
            None,
            "STARTTLS",
        ),
        (
            "STARTTLS",
            smtplib.SMTPResponseException(454, b"TLS unavailable"),
            ErroreSmtpRetryable,
            "SMTP_TLS_FAILED",
            454,
            "STARTTLS",
        ),
        (
            "STARTTLS",
            smtplib.SMTPNotSupportedError("TLS"),
            ErroreSmtpPermanente,
            "SMTP_TLS_FAILED",
            None,
            "STARTTLS",
        ),
        (
            "consegna",
            smtplib.SMTPSenderRefused(530, b"authentication required", "from@example.invalid"),
            ErroreSmtpPermanente,
            "SMTP_AUTH_FAILED",
            530,
            "MAIL FROM",
        ),
        (
            "consegna",
            smtplib.SMTPSenderRefused(550, b"sender", "from@example.invalid"),
            ErroreSmtpPermanente,
            "SMTP_SENDER_REFUSED",
            550,
            "MAIL FROM",
        ),
        (
            "consegna",
            smtplib.SMTPDataError(451, b"data"),
            ErroreSmtpRetryable,
            "SMTP_CONTENT_REFUSED",
            451,
            "DATA",
        ),
        (
            "consegna",
            smtplib.SMTPRecipientsRefused({"demo@example.invalid": (550, b"no")}),
            ErroreSmtpPermanente,
            "SMTP_RECIPIENT_REFUSED",
            550,
            "RCPT TO",
        ),
        (
            "consegna",
            smtplib.SMTPServerDisconnected("persa"),
            EsitoSmtpIncerto,
            "SMTP_OUTCOME_UNCERTAIN",
            None,
            "consegna",
        ),
        (
            "consegna",
            ssl.SSLError("persa"),
            EsitoSmtpIncerto,
            "SMTP_OUTCOME_UNCERTAIN",
            None,
            "consegna",
        ),
    ],
)
def test_classificazione_per_fase(fase, errore, tipo, codice, smtp, fase_attesa):
    sessione = _Sessione(errore, fase)
    with pytest.raises(tipo) as fallimento:
        sessione.trasporto().invia(_messaggio())
    diagnosi = fallimento.value.diagnostica
    assert (diagnosi.codice, diagnosi.smtp, diagnosi.fase) == (codice, smtp, fase_attesa)
    assert sessione.comandi[-1] == ("connessione" if fase == "connessione" else "QUIT")


def test_rifiuto_restituito_dal_trasporto_conserva_il_codice(monkeypatch):
    sessione = _Sessione()
    monkeypatch.setattr(
        sessione, "send_message", lambda *a, **kw: {"private@example.invalid": (450, b"x")}
    )
    with pytest.raises(ErroreSmtpRetryable) as e:
        sessione.trasporto().invia(_messaggio())
    assert e.value.diagnostica.smtp == 450
    assert e.value.diagnostica.codice == "SMTP_RECIPIENT_REFUSED"
    assert "private@" not in str(e.value)


def test_errore_quit_dopo_accettazione_non_invalida_la_consegna():
    sessione = _Sessione(smtplib.SMTPServerDisconnected(), "QUIT")
    assert sessione.trasporto().invia(_messaggio()).message_id
    assert sessione.comandi[-2:] == ["QUIT", "chiusura"]


def test_menzione_ipotetica_di_scadenza_non_basta():
    rifiuto = smtplib.SMTPAuthenticationError(535, b"Invalid credentials or password expired")
    sessione = _Sessione(rifiuto, "AUTH")
    with pytest.raises(ErroreSmtpPermanente) as e:
        sessione.trasporto().verifica_autenticazione()
    assert e.value.diagnostica.codice == "SMTP_AUTH_FAILED"


def test_risposta_anomala_a_data_non_consente_retry():
    sessione = _Sessione(smtplib.SMTPDataError(251, b"unexpected"), "consegna")
    with pytest.raises(EsitoSmtpIncerto) as e:
        sessione.trasporto().invia(_messaggio())
    assert e.value.diagnostica.fase == "DATA"
    assert e.value.diagnostica.smtp == 251
