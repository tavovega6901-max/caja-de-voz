"""Skill de Alexa con el SDK oficial (ask-sdk).

Flujo:
  "cobra 200 pesos a Juan"  -> CobrarIntent: valida y guarda el cobro PENDIENTE en la sesión. No cobra.
  "cobra un café latte a Juan" -> CobrarProductoIntent: igual, pero el precio sale de la lista de productos.
  "agrega una concha"       -> AgregarProductoIntent: suma productos al pedido pendiente, antes del código.
  "uno dos tres cuatro"     -> CodigoIntent: compara contra ALEXA_CODIGO_HASH; si es correcto, crea el cobro.
                               Dos códigos incorrectos en la sesión cancelan el cobro pendiente.
  "¿ya pagó Juan?"          -> EstadoIntent: estado del último cobro (de Juan, si se nombra).

Los handlers del SDK son síncronos y corren en un hilo aparte; para crear el cobro
(que es async) se usa anyio.from_thread.run, que lo ejecuta en el loop principal.
"""

import hmac
import logging
import re
import threading
from collections import deque
from decimal import Decimal, InvalidOperation
from html import escape

import anyio.from_thread
from ask_sdk_core.dispatch_components import AbstractExceptionHandler, AbstractRequestHandler
from ask_sdk_core.handler_input import HandlerInput
from ask_sdk_core.skill_builder import SkillBuilder
from ask_sdk_core.utils import get_slot_value, is_intent_name, is_request_type
from ask_sdk_model.dialog.dynamic_entities_directive import DynamicEntitiesDirective
from ask_sdk_model.er.dynamic import Entity, EntityListItem, EntityValueAndSynonyms, UpdateBehavior
from ask_sdk_webservice_support.verifier import AbstractVerifier
from ask_sdk_webservice_support.webservice_handler import WebserviceSkillHandler

from .. import catalogo, tiempo
from ..esquemas import CobroEntrada
from ..servicio import Contexto, ErrorCobro, a_pesos, crear_cobro, estado_efectivo, ultimo_cobro
from .codigo import PATRON_CODIGO, verificar_codigo

log = logging.getLogger(__name__)

FALLOS_POR_SESION = 2
EJEMPLO = "Di, por ejemplo: cobra doscientos pesos a Juan."
EJEMPLO_PRODUCTO = "Dime qué producto cobro."
MAX_CANTIDAD = 50
MAX_ENTIDADES = 100  # límite de Alexa para entidades dinámicas
NUMEROS = {"un": 1, "una": 1, "uno": 1, "dos": 2, "tres": 3, "cuatro": 4, "cinco": 5, "seis": 6, "siete": 7, "ocho": 8, "nueve": 9, "diez": 10}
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
    pesos = str(NUMEROS.get(pesos.strip().lower(), pesos))  # a veces Alexa manda "un" en vez de "1"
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


def _valor(handler_input: HandlerInput, slot: str) -> str:
    """Lo que Alexa oyó en ese hueco; vacío si no lo entendió (Alexa manda "?")."""
    valor = (get_slot_value(handler_input, slot) or "").strip()
    return "" if valor == "?" else valor


def separar_cantidad(cantidad: str, producto: str) -> tuple[int | None, str]:
    """Junta el hueco {cantidad} con un posible número al inicio de {producto} ("dos conchas").
    Devuelve (None, producto) si la cantidad no se puede usar."""
    producto = re.sub(r"\s+(al|para el|a el) cliente$", "", producto.strip(), flags=re.IGNORECASE)
    primera, _, resto = producto.partition(" ")
    if not cantidad and resto and (primera.lower() in NUMEROS or re.fullmatch(r"[0-9]{1,3}", primera)):
        cantidad, producto = str(NUMEROS.get(primera.lower(), primera)), resto
    if not cantidad:
        return 1, producto
    if not re.fullmatch(r"[0-9]{1,3}", cantidad) or not 1 <= int(cantidad) <= MAX_CANTIDAD:
        return None, producto
    return int(cantidad), producto


_NUMERO = r"(?:" + "|".join(NUMEROS) + r"|[0-9]{1,3})"
_ENTRE_PRODUCTOS = re.compile(rf"\s*,\s*(?:y\s+)?|\s+(?:y|más)\s+|\s+(?={_NUMERO}\s)", re.IGNORECASE)


def separar_productos(lista: list[catalogo.Renglon], dicho: str) -> list[str]:
    """«café latte y un sándwich de pavo» -> dos productos. Si un producto de la lista lleva
    "y" o un número en el nombre («sándwich de jamón y queso»), no se parte."""
    cortes = [(0, 0)] + [m.span() for m in _ENTRE_PRODUCTOS.finditer(dicho)] + [(len(dicho), len(dicho))]
    productos, i = [], 0
    while i < len(cortes) - 1:
        for j in range(len(cortes) - 1, i, -1):  # primero el trozo más largo que sea un solo producto
            trozo = dicho[cortes[i][1] : cortes[j][0]].strip()
            if j == i + 1 or catalogo.contiene(lista, separar_cantidad("", trozo)[1]):
                break
        if trozo:
            productos.append(trozo)
        i = j
    return productos


def resumir_pedido(productos: list[tuple[str, int]]) -> str:
    """El concepto del cobro, en los 40 caracteres que permite Pey."""
    partes = [f"{piezas} x {nombre}" for nombre, piezas in productos]
    completo = ", ".join(partes)
    if len(completo) <= 40 or len(partes) == 1:
        return completo[:40].strip()
    return f"{partes[0][:32].strip()} y {len(partes) - 1} más"


def _entidades_dinamicas(productos: list[catalogo.Renglon]) -> DynamicEntitiesDirective:
    """Le enseña a Alexa los productos de la lista actual, sin volver a construir la skill."""
    valores = [
        Entity(id=f"p{n}", name=EntityValueAndSynonyms(value=p.nombre)) for n, p in enumerate(productos[:MAX_ENTIDADES])
    ]
    return DynamicEntitiesDirective(update_behavior=UpdateBehavior.REPLACE, types=[EntityListItem(name="PRODUCTO", values=valores)])


def _decir_minutos(segundos: int) -> str:
    minutos = max(1, -(-segundos // 60))
    return "1 minuto" if minutos == 1 else f"{minutos} minutos"


# ---------- handlers ----------


class _Base(AbstractRequestHandler):
    def __init__(self, ctx: Contexto, limitador: LimitadorCodigo):
        self.ctx = ctx
        self.limitador = limitador

    @property
    def maximo(self) -> Decimal:
        """Lo más que se puede cobrar por voz. En modo real cuenta también PEY_MAX_PESOS: así se
        avisa antes de pedir el código y no después."""
        s = self.ctx.settings
        return min(s.monto_maximo_voz_pesos, s.pey_max_pesos) if self.ctx.pey.modo == "real" else s.monto_maximo_voz_pesos

    def pedir_codigo(self, handler_input: HandlerInput, monto: Decimal, cliente: str, concepto: str | None = None, detalle: str = ""):
        """Deja el cobro pendiente en la sesión y pide el código. Aquí todavía NO se cobra."""
        rb = handler_input.response_builder
        sesion = handler_input.attributes_manager.session_attributes
        maximo = self.maximo
        if monto > maximo:
            sesion.pop("pendiente", None)
            return rb.speak(
                f"{detalle}Por voz solo puedo cobrar hasta {decir_monto(maximo)}. No hice ningún cobro."
            ).set_should_end_session(True).response

        cliente = cliente[:60] or "Cliente"
        sesion["pendiente"] = {"monto": str(monto), "cliente": cliente} | ({"concepto": concepto} if concepto else {})
        sesion.setdefault("fallos", 0)  # no se reinicia: pedir otro cobro no regala intentos
        return (
            rb.speak(f"{detalle}Para cobrar {decir_monto(monto)}{_a_quien(cliente)}, dime tu código de confirmación.")
            .ask("Dime tu código de cuatro dígitos.")
            .response
        )

    def si_bloqueada(self, handler_input: HandlerInput):
        espera = self.limitador.segundos_bloqueado()
        if not espera:
            return None
        handler_input.attributes_manager.session_attributes.clear()
        return (
            handler_input.response_builder.speak(f"La caja está bloqueada por seguridad. Intenta en {_decir_minutos(espera)}.")
            .set_should_end_session(True)
            .response
        )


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
        rb = handler_input.response_builder
        productos = catalogo.listar(self.ctx.sesiones)
        if productos:
            rb.add_directive(_entidades_dinamicas(productos))
        return rb.speak(f"Caja lista. {EJEMPLO}").ask("¿Qué cobro hago?").response


class Cobrar(_Base):
    def can_handle(self, handler_input):
        return is_intent_name("CobrarIntent")(handler_input)

    def handle(self, handler_input):
        if bloqueada := self.si_bloqueada(handler_input):
            return bloqueada
        monto = leer_monto(get_slot_value(handler_input, "pesos"), get_slot_value(handler_input, "centavos"))
        if monto is None or monto <= 0:
            return handler_input.response_builder.speak(f"No entendí el monto. {EJEMPLO}").ask(EJEMPLO).response
        return self.pedir_codigo(handler_input, monto, _valor(handler_input, "cliente"))


class CobrarUnPeso(_Base):
    """"Un peso" tiene su propio intent: AMAZON.NUMBER no siempre convierte "un" en 1."""

    def can_handle(self, handler_input):
        return is_intent_name("CobrarUnPesoIntent")(handler_input)

    def handle(self, handler_input):
        return self.si_bloqueada(handler_input) or self.pedir_codigo(
            handler_input, Decimal("1.00"), _valor(handler_input, "cliente")
        )


class ErrorPedido(Exception):
    """El pedido no se puede cobrar; el mensaje es lo que dice Alexa."""


class _ConProductos(_Base):
    """Lo común entre pedir productos y agregarlos a un pedido que espera código."""

    def leer_pedido(self, handler_input: HandlerInput, lista: list[catalogo.Renglon]) -> list[tuple[catalogo.Renglon, int]]:
        """Los productos que se dijeron, con su cantidad. ErrorPedido si alguno no se entiende:
        nunca se cobra un pedido a medias."""
        dichos = []
        for sufijo in ("", "Dos", "Tres"):
            producto = _valor(handler_input, f"producto{sufijo}")
            cantidad = _valor(handler_input, f"cantidad{sufijo}")
            if not producto and not cantidad and sufijo:
                continue
            # Alexa puede meter varios productos en un solo hueco: "café latte y un sándwich de pavo".
            trozos = separar_productos(lista, producto) or [""]
            dichos.append((cantidad, trozos[0]))
            dichos += [("", trozo) for trozo in trozos[1:]]
        log.info("Alexa: pedido de productos %s", dichos)

        pedido = []
        for cantidad, dicho in dichos:
            piezas, dicho = separar_cantidad(cantidad, dicho)
            if piezas is None:
                raise ErrorPedido(f"Puedo cobrar de 1 a {MAX_CANTIDAD} piezas de cada producto.")
            if not dicho:
                raise ErrorPedido("No escuché el producto.")
            encontrados = catalogo.buscar(lista, dicho)
            if not encontrados:
                raise ErrorPedido(f"No tengo {escape(dicho)} en la lista de productos.")
            if len(encontrados) > 1:
                opciones = [escape(r.nombre) for r in encontrados[:4]]
                raise ErrorPedido(f"Tengo {', '.join(opciones[:-1])} y {opciones[-1]}. Dime el nombre completo.")
            pedido.append((encontrados[0], piezas))
        return pedido

    def cobrar_pedido(self, handler_input: HandlerInput, pedido: list[tuple[catalogo.Renglon, int]], cliente: str):
        juntos: dict[str, tuple[catalogo.Renglon, int]] = {}
        for renglon, piezas in pedido:  # "una concha y una concha" son dos conchas
            juntos[renglon.nombre] = (renglon, piezas + juntos.get(renglon.nombre, (renglon, 0))[1])
        detalle = ""
        for renglon, piezas in juntos.values():
            if piezas == 1:
                detalle += f"{escape(renglon.nombre)}, {decir_monto(renglon.precio)}. "
            else:
                detalle += f"{piezas} de {escape(renglon.nombre)}, a {decir_monto(renglon.precio)} cada uno. "
        total = sum((r.precio * n for r, n in juntos.values()), Decimal(0))
        if total > self.maximo:
            detalle += f"Son {decir_monto(total)}. "
        respuesta = self.pedir_codigo(handler_input, total, cliente, resumir_pedido([(r.nombre, n) for r, n in juntos.values()]), detalle)
        pendiente = handler_input.attributes_manager.session_attributes.get("pendiente")
        if pendiente:  # para poder agregarle más productos antes del código
            pendiente["productos"] = [[r.nombre, n] for r, n in juntos.values()]
        return respuesta


class CobrarProducto(_ConProductos):
    def can_handle(self, handler_input):
        return is_intent_name("CobrarProductoIntent")(handler_input)

    def handle(self, handler_input):
        if bloqueada := self.si_bloqueada(handler_input):
            return bloqueada
        # Si algo de este pedido no se entiende, no debe quedar vivo el cobro anterior:
        # el código que se diga después cobraría otra cosa.
        handler_input.attributes_manager.session_attributes.pop("pendiente", None)
        cliente = _valor(handler_input, "cliente")
        cantidad, dicho = separar_cantidad(_valor(handler_input, "cantidad"), _valor(handler_input, "producto"))
        if cantidad and dicho.lower() in ("peso", "pesos") and not _valor(handler_input, "productoDos"):
            # "cobra 5 pesos" que Alexa tomó como producto
            return self.pedir_codigo(handler_input, Decimal(cantidad).quantize(Decimal("0.01")), cliente)
        try:
            pedido = self.leer_pedido(handler_input, catalogo.listar(self.ctx.sesiones))
        except ErrorPedido as exc:
            return handler_input.response_builder.speak(f"{exc} Pídeme el cobro otra vez.").ask(EJEMPLO_PRODUCTO).response
        return self.cobrar_pedido(handler_input, pedido, cliente)


class AgregarProducto(_ConProductos):
    """"Agrega una concha", antes de decir el código."""

    def can_handle(self, handler_input):
        return is_intent_name("AgregarProductoIntent")(handler_input)

    def handle(self, handler_input):
        if bloqueada := self.si_bloqueada(handler_input):
            return bloqueada
        pendiente = handler_input.attributes_manager.session_attributes.get("pendiente") or {}
        lista = catalogo.listar(self.ctx.sesiones)
        precios = {r.nombre: r for r in lista}
        anteriores = pendiente.get("productos") or []
        try:
            if pendiente and not anteriores:
                raise ErrorPedido("Ese cobro es por monto y no le puedo agregar productos.")
            if any(nombre not in precios for nombre, _ in anteriores):
                raise ErrorPedido("La lista de productos cambió.")
            nuevos = self.leer_pedido(handler_input, lista)
        except ErrorPedido as exc:
            sigue = f" Tu pedido sigue en {decir_monto(Decimal(pendiente['monto']))}. Dime tu código o agrega otro producto." if pendiente else ""
            return handler_input.response_builder.speak(f"{exc}{sigue}").ask(EJEMPLO_PRODUCTO).response
        pedido = [(precios[nombre], int(piezas)) for nombre, piezas in anteriores] + nuevos
        return self.cobrar_pedido(handler_input, pedido, pendiente.get("cliente", ""))


class Codigo(_Base):
    def can_handle(self, handler_input):
        return is_intent_name("CodigoIntent")(handler_input)

    def handle(self, handler_input):
        rb = handler_input.response_builder
        sesion = handler_input.attributes_manager.session_attributes
        pendiente = sesion.get("pendiente")
        if not pendiente:
            return rb.speak(f"No hay ningún cobro esperando código. {EJEMPLO}").ask(EJEMPLO).response

        if bloqueada := self.si_bloqueada(handler_input):
            return bloqueada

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
            concepto = str(pendiente["concepto"])[:40] if pendiente.get("concepto") else None
        except (InvalidOperation, KeyError, TypeError):
            return rb.speak("No pude leer el cobro pendiente. Pídelo otra vez.").set_should_end_session(True).response
        if not (0 < monto <= self.maximo):
            return rb.speak("Ese monto ya no es válido. Pide el cobro otra vez.").set_should_end_session(True).response

        try:
            cobro = anyio.from_thread.run(crear_cobro, self.ctx, CobroEntrada(monto=monto, cliente=cliente, concepto=concepto, canal="qr"))
        except ErrorCobro as exc:
            if exc.status_code == 422:
                frase = "No hice el cobro porque pasa el tope configurado en la caja."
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
            "Puedo cobrar con CoDi. Di: cobra doscientos pesos a Juan, o di un producto de tu lista, "
            "por ejemplo: cobra un café latte y una concha. Te pediré tu código para confirmar. "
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
    for clase in (SesionTerminada, UsuarioAjeno, Bienvenida, Cobrar, CobrarUnPeso, CobrarProducto, AgregarProducto, Codigo, Estado, Ayuda, Salir, NoEntendi):
        sb.add_request_handler(clase(ctx, limitador))
    sb.add_exception_handler(ErrorInesperado())
    por_defecto = verificadores is None
    return WebserviceSkillHandler(
        skill=sb.create(), verify_signature=por_defecto, verify_timestamp=por_defecto, verifiers=verificadores
    )
