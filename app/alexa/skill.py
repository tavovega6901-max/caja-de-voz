"""Skill de Alexa con el SDK oficial (ask-sdk).

Flujo:
  "cobra 200 pesos a Juan"  -> CobrarIntent: valida y guarda el cobro PENDIENTE en la sesión. No cobra.
  "uno dos tres cuatro"     -> CodigoIntent: compara contra ALEXA_CODIGO_HASH; si es correcto, crea el cobro.
                               Dos códigos incorrectos en la sesión cancelan el cobro pendiente.
  "¿ya pagó Juan?"          -> EstadoIntent: estado del último cobro (de Juan, si se nombra).

Los handlers del SDK son síncronos y corren en un hilo aparte; para crear el cobro
(que es async) se usa anyio.from_thread.run, que lo ejecuta en el loop principal.
"""

import hmac
import logging
import threading
from collections import deque
from decimal import Decimal, InvalidOperation
from html import escape

import anyio.from_thread
from ask_sdk_core.dispatch_components import AbstractExceptionHandler, AbstractRequestHandler
from ask_sdk_core.handler_input import HandlerInput
from ask_sdk_core.skill_builder import SkillBuilder
from ask_sdk_core.utils import get_slot_value, is_intent_name, is_request_type
from ask_sdk_webservice_support.verifier import AbstractVerifier
from ask_sdk_webservice_support.webservice_handler import WebserviceSkillHandler

from .. import tiempo
from ..esquemas import CobroEntrada
from ..servicio import Contexto, ErrorCobro, a_pesos, crear_cobro, estado_efectivo, ultimo_cobro
from .codigo import PATRON_CODIGO, verificar_codigo

log = logging.getLogger(__name__)

FALLOS_POR_SESION = 2
EJEMPLO = "Di, por ejemplo: cobra doscientos pesos a Juan."
FRASES_ESTADO = {
    "pendiente": "está pendiente de pago",
    "pagado": "ya está pagado",
    "pago_incompleto": "tiene un pago incompleto",
    "expirado": "expiró sin pagarse",
    "error": "no se pudo crear",
    "rechazado": "fue rechazado",
}


# ---------- utilidades ----------


class LimitadorCodigo:
    """Además de los 2 intentos por sesión: 5 fallos en 15 minutos bloquean la caja por voz.
    Así nadie puede probar códigos abriendo sesiones nuevas una y otra vez."""

    def __init__(self, max_fallos: int = 5, ventana_s: int = 900):
        self._max = max_fallos
        self._ventana = ventana_s
        self._fallos: deque[int] = deque()
        self._candado = threading.Lock()

    def segundos_bloqueado(self) -> int:
        with self._candado:
            ahora = tiempo.ahora()
            while self._fallos and self._fallos[0] <= ahora - self._ventana:
                self._fallos.popleft()
            if len(self._fallos) >= self._max:
                return self._fallos[0] + self._ventana - ahora
            return 0

    def registrar_fallo(self) -> None:
        with self._candado:
            self._fallos.append(tiempo.ahora())


def leer_monto(pesos: str | None, centavos: str | None) -> Decimal | None:
    if not pesos or pesos == "?":
        return None
    try:
        monto = Decimal(pesos)
    except InvalidOperation:
        return None
    if not monto.is_finite():
        return None
    if centavos not in (None, "", "?"):
        if not centavos.isdigit() or int(centavos) > 99:
            return None
        monto += Decimal(int(centavos)) / 100
    if monto != monto.quantize(Decimal("0.01")):
        return None
    return monto.quantize(Decimal("0.01"))


def decir_monto(monto: Decimal) -> str:
    pesos = int(monto)
    centavos = int((monto - pesos) * 100)
    if pesos == 0:
        return f"{centavos} centavos"
    texto = "1 peso" if pesos == 1 else f"{pesos} pesos"
    if centavos:
        texto += f" con {centavos} centavos"
    return texto


def _a_quien(cliente: str) -> str:
    return "" if cliente == "Cliente" else f" a {escape(cliente)}"


def _decir_minutos(segundos: int) -> str:
    minutos = max(1, -(-segundos // 60))
    return "1 minuto" if minutos == 1 else f"{minutos} minutos"


# ---------- handlers ----------


class _Base(AbstractRequestHandler):
    def __init__(self, ctx: Contexto, limitador: LimitadorCodigo):
        self.ctx = ctx
        self.limitador = limitador


class SesionTerminada(_Base):
    def can_handle(self, handler_input: HandlerInput) -> bool:
        return is_request_type("SessionEndedRequest")(handler_input)

    def handle(self, handler_input: HandlerInput):
        return handler_input.response_builder.response


class UsuarioAjeno(_Base):
    """Va antes que todos: si el userId no es el de ALEXA_USER_ID, no se hace nada."""

    def can_handle(self, handler_input: HandlerInput) -> bool:
        usuario = handler_input.request_envelope.context.system.user.user_id or ""
        esperado = self.ctx.settings.alexa_user_id.get_secret_value()
        return not hmac.compare_digest(usuario.encode(), esperado.encode())

    def handle(self, handler_input: HandlerInput):
        log.warning("Alexa: petición de un usuario no autorizado; se ignora")
        return handler_input.response_builder.speak("Esta caja no reconoce tu cuenta de Alexa.").set_should_end_session(True).response


class Bienvenida(_Base):
    def can_handle(self, handler_input):
        return is_request_type("LaunchRequest")(handler_input)

    def handle(self, handler_input):
        return handler_input.response_builder.speak(f"Caja lista. {EJEMPLO}").ask("¿Qué cobro hago?").response


class Cobrar(_Base):
    def can_handle(self, handler_input):
        return is_intent_name("CobrarIntent")(handler_input)

    def handle(self, handler_input):
        rb = handler_input.response_builder
        sesion = handler_input.attributes_manager.session_attributes

        espera = self.limitador.segundos_bloqueado()
        if espera:
            sesion.pop("pendiente", None)
            return rb.speak(f"La caja está bloqueada por seguridad. Intenta en {_decir_minutos(espera)}.").set_should_end_session(True).response

        monto = leer_monto(get_slot_value(handler_input, "pesos"), get_slot_value(handler_input, "centavos"))
        if monto is None or monto <= 0:
            return rb.speak(f"No entendí el monto. {EJEMPLO}").ask(EJEMPLO).response

        maximo = self.ctx.settings.monto_maximo_voz_pesos
        if monto > maximo:
            sesion.pop("pendiente", None)
            return rb.speak(
                f"Por voz solo puedo cobrar hasta {decir_monto(maximo)}. No hice ningún cobro."
            ).set_should_end_session(True).response

        cliente = (get_slot_value(handler_input, "cliente") or "").strip()[:60]
        cliente = cliente if cliente and cliente != "?" else "Cliente"
        sesion["pendiente"] = {"monto": str(monto), "cliente": cliente}
        sesion.setdefault("fallos", 0)  # no se reinicia: pedir otro cobro no regala intentos
        return (
            rb.speak(f"Para cobrar {decir_monto(monto)}{_a_quien(cliente)}, dime tu código de confirmación.")
            .ask("Dime tu código de cuatro dígitos.")
            .response
        )


class Codigo(_Base):
    def can_handle(self, handler_input):
        return is_intent_name("CodigoIntent")(handler_input)

    def handle(self, handler_input):
        rb = handler_input.response_builder
        sesion = handler_input.attributes_manager.session_attributes
        pendiente = sesion.get("pendiente")
        if not pendiente:
            return rb.speak(f"No hay ningún cobro esperando código. {EJEMPLO}").ask(EJEMPLO).response

        espera = self.limitador.segundos_bloqueado()
        if espera:
            sesion.clear()
            return rb.speak(f"La caja está bloqueada por seguridad. Intenta en {_decir_minutos(espera)}.").set_should_end_session(True).response

        codigo = get_slot_value(handler_input, "codigo") or ""
        if not PATRON_CODIGO.match(codigo):
            return rb.speak("No escuché bien el código. Dímelo otra vez, dígito por dígito.").ask("Dime tu código.").response

        if not verificar_codigo(codigo, self.ctx.settings.alexa_codigo_hash.get_secret_value()):
            self.limitador.registrar_fallo()
            fallos = int(sesion.get("fallos", 0)) + 1
            sesion["fallos"] = fallos
            log.warning("Alexa: código incorrecto (%s de %s en esta sesión)", fallos, FALLOS_POR_SESION)
            if fallos >= FALLOS_POR_SESION:
                sesion.clear()
                return rb.speak("Código incorrecto otra vez. Cancelé el cobro.").set_should_end_session(True).response
            return rb.speak("Código incorrecto. Te queda un intento.").ask("Dime tu código.").response

        # Código correcto: ahora sí se cobra. Se vuelve a validar lo que trae la sesión.
        sesion.clear()
        try:
            monto = Decimal(str(pendiente["monto"]))
            cliente = str(pendiente.get("cliente") or "Cliente")[:60]
        except (InvalidOperation, KeyError, TypeError):
            return rb.speak("No pude leer el cobro pendiente. Pídelo otra vez.").set_should_end_session(True).response
        if not (0 < monto <= self.ctx.settings.monto_maximo_voz_pesos):
            return rb.speak("Ese monto ya no es válido. Pide el cobro otra vez.").set_should_end_session(True).response

        try:
            cobro = anyio.from_thread.run(crear_cobro, self.ctx, CobroEntrada(monto=monto, cliente=cliente, canal="qr"))
        except ErrorCobro as exc:
            if exc.status_code == 422:
                frase = "Pey no permitió el cobro porque pasa el tope de pruebas configurado."
            else:
                frase = "No pude crear el cobro con Pey. Intenta de nuevo en un momento."
            return rb.speak(frase).set_should_end_session(True).response

        folio = cobro.folio.removeprefix("CV-")
        return (
            rb.speak(
                f"Listo. Cobro de {decir_monto(a_pesos(cobro.monto_centavos))}{_a_quien(cobro.cliente)}, "
                f'folio <say-as interpret-as="characters">{folio}</say-as>. El código QR ya está en la pantalla.'
            )
            .set_should_end_session(True)
            .response
        )


class Estado(_Base):
    def can_handle(self, handler_input):
        return is_intent_name("EstadoIntent")(handler_input)

    def handle(self, handler_input):
        cliente = (get_slot_value(handler_input, "cliente") or "").strip()
        cliente = "" if cliente == "?" else cliente
        cobro = ultimo_cobro(self.ctx, cliente or None)
        if cobro is None:
            frase = f"No encontré cobros a {escape(cliente)}." if cliente else "Todavía no hay cobros."
        else:
            estado = estado_efectivo(cobro)
            frase = (
                f"El cobro de {decir_monto(a_pesos(cobro.monto_centavos))}{_a_quien(cobro.cliente)} "
                f"{FRASES_ESTADO.get(estado, 'está en estado ' + estado)}."
            )
        return handler_input.response_builder.speak(frase).set_should_end_session(True).response


class Ayuda(_Base):
    def can_handle(self, handler_input):
        return is_intent_name("AMAZON.HelpIntent")(handler_input)

    def handle(self, handler_input):
        texto = (
            "Puedo cobrar con CoDi. Di: cobra doscientos pesos a Juan, y te pediré tu código para confirmar. "
            "También puedes preguntar: ¿ya pagó Juan?"
        )
        return handler_input.response_builder.speak(texto).ask(EJEMPLO).response


class Salir(_Base):
    def can_handle(self, handler_input):
        return any(
            is_intent_name(n)(handler_input) for n in ("AMAZON.CancelIntent", "AMAZON.StopIntent", "AMAZON.NavigateHomeIntent")
        )

    def handle(self, handler_input):
        sesion = handler_input.attributes_manager.session_attributes
        frase = "Listo, no cobré nada." if sesion.get("pendiente") else "Hasta luego."
        sesion.clear()
        return handler_input.response_builder.speak(frase).set_should_end_session(True).response


class NoEntendi(_Base):
    def can_handle(self, handler_input):
        return is_intent_name("AMAZON.FallbackIntent")(handler_input)

    def handle(self, handler_input):
        if handler_input.attributes_manager.session_attributes.get("pendiente"):
            return handler_input.response_builder.speak("No entendí. Dime tu código de cuatro dígitos.").ask("Dime tu código.").response
        return handler_input.response_builder.speak(f"No entendí. {EJEMPLO}").ask(EJEMPLO).response


class ErrorInesperado(AbstractExceptionHandler):
    def can_handle(self, handler_input, exception):
        return True

    def handle(self, handler_input, exception):
        log.error("Alexa: error inesperado (%s)", type(exception).__name__, exc_info=exception)
        return handler_input.response_builder.speak("Hubo un problema con la caja. Revisa la pantalla.").set_should_end_session(True).response


def crear_manejador_alexa(ctx: Contexto, verificadores: list[AbstractVerifier] | None = None) -> WebserviceSkillHandler:
    """Con verificadores=None (siempre en producción) se validan FIRMA y TIMESTAMP de Amazon.
    Las pruebas pasan su propia lista porque no tienen el certificado de Amazon."""
    sb = SkillBuilder()
    sb.skill_id = ctx.settings.alexa_skill_id  # el SDK rechaza peticiones de otra skill
    limitador = LimitadorCodigo()
    for clase in (SesionTerminada, UsuarioAjeno, Bienvenida, Cobrar, Codigo, Estado, Ayuda, Salir, NoEntendi):
        sb.add_request_handler(clase(ctx, limitador))
    sb.add_exception_handler(ErrorInesperado())
    por_defecto = verificadores is None
    return WebserviceSkillHandler(
        skill=sb.create(), verify_signature=por_defecto, verify_timestamp=por_defecto, verifiers=verificadores
    )
