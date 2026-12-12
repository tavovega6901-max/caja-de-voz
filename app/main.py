"""Caja de voz: API FastAPI.

Arranque local:  uvicorn app.main:create_app --factory --reload
"""

import hmac
import io
import logging
from contextlib import asynccontextmanager
from pathlib import Path
from typing import TYPE_CHECKING

import segno
from ask_sdk_core.exceptions import AskSdkException
from fastapi import Depends, FastAPI, HTTPException, Path as RutaParam, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse, RedirectResponse, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import ValidationError
from sqlalchemy import text
from starlette.concurrency import run_in_threadpool

from . import catalogo, demo
from .config import Settings
from .db import Base, crear_fabrica_sesiones, crear_motor
from .esquemas import CobroEntrada, CobroSalida
from .pantallas import HubPantallas
from .pey import PeyClient, PeyClientSimulado, crear_cliente_pey
from .seguridad import CABECERAS, leer_cuerpo, pagina
from .servicio import (
    Contexto,
    ErrorCobro,
    a_pesos,
    a_salida,
    buscar_por_folio,
    crear_cobro,
    estado_efectivo,
    mensaje_pantalla,
    recibir_webhook,
    ultimo_cobro_visible,
)

if TYPE_CHECKING:  # solo para el editor: importarlo de verdad carga certvalidator/oscrypto
    from ask_sdk_webservice_support.verifier import AbstractVerifier

log = logging.getLogger("caja")
ESTATICOS = Path(__file__).parent / "static"
PATRON_FOLIO = r"^(CV|DM)-[A-Z0-9]{6}$"


def create_app(
    settings: Settings | None = None,
    pey: PeyClient | None = None,
    verificadores_alexa: "list[AbstractVerifier] | None" = None,
) -> FastAPI:
    """verificadores_alexa solo lo usan las pruebas. En producción queda en None y se
    validan firma y timestamp de Amazon. No hay variable de entorno para apagarlo."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    settings = settings or Settings()
    motor = crear_motor(settings.database_url)
    ctx = Contexto(
        settings=settings,
        sesiones=crear_fabrica_sesiones(motor),
        pey=pey or crear_cliente_pey(settings),
        hub=HubPantallas(),
    )
    manejador_alexa = None
    if settings.alexa_configurada:
        # Import tardío: el verificador del SDK carga certvalidator -> oscrypto, que en algunos
        # servidores no detecta la versión de OpenSSL. Si falla, solo /alexa queda fuera (503);
        # la pantalla, los cobros y los webhooks siguen funcionando.
        try:
            from .alexa.skill import crear_manejador_alexa

            manejador_alexa = crear_manejador_alexa(ctx, verificadores_alexa)
        except Exception:
            log.exception("No se pudo cargar la skill de Alexa; /alexa responderá 503")

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        Base.metadata.create_all(motor)
        log.info("Caja de voz lista. Modo Pey: %s", ctx.pey.modo.upper())
        if manejador_alexa is None:
            log.info("Alexa sin configurar (faltan ALEXA_SKILL_ID, ALEXA_USER_ID o ALEXA_CODIGO_HASH): /alexa responde 503")
        if ctx.pey.modo == "real":
            log.warning("MODO REAL: cobros reales en producción, tope PEY_MAX_PESOS=$%s", settings.pey_max_pesos)
        yield
        await ctx.pey.cerrar()
        motor.dispose()

    en_produccion = settings.pey_modo == "real"
    # En producción no se publica la documentación interactiva de la API.
    sin_docs = dict(docs_url=None, redoc_url=None, openapi_url=None) if en_produccion else {}
    app = FastAPI(title="Caja de voz", version="0.1.0", lifespan=lifespan, **sin_docs)
    app.state.ctx = ctx

    @app.middleware("http")
    async def cabeceras_de_seguridad(request: Request, siguiente):
        largo = request.headers.get("content-length", "0")
        if not largo.isdigit() or int(largo) > catalogo.MAX_BYTES:
            respuesta = JSONResponse({"detail": "El archivo pesa más de 1 MB."}, status_code=413)
        else:
            respuesta = await siguiente(request)
        for nombre, valor in CABECERAS.items():
            respuesta.headers.setdefault(nombre, valor)
        return respuesta

    bearer = HTTPBearer(auto_error=False)

    def requiere_token(cred: HTTPAuthorizationCredentials | None = Depends(bearer)) -> None:
        esperado = settings.caja_api_token.get_secret_value().encode()
        if cred is None or not hmac.compare_digest(cred.credentials.encode(), esperado):
            raise HTTPException(401, "Token inválido o ausente", headers={"WWW-Authenticate": "Bearer"})

    def cobro_o_404(folio: str):
        cobro = buscar_por_folio(ctx, folio)
        if cobro is None:
            raise HTTPException(404, "No existe ese folio")
        return cobro

    # ---------- rutas ----------

    @app.get("/", include_in_schema=False)
    async def inicio():
        return RedirectResponse("/demo" if settings.demo_publica else "/pantalla")

    @app.get("/salud", tags=["sistema"])
    async def salud():
        try:
            with ctx.sesiones() as s:
                s.execute(text("SELECT 1"))
            base = "ok"
        except Exception:
            log.exception("La base de datos no responde")
            base = "falla"
        cuerpo = {"ok": base == "ok", "modo_pey": ctx.pey.modo, "base_de_datos": base}
        return JSONResponse(cuerpo, status_code=200 if base == "ok" else 503)

    @app.post("/cobros", status_code=201, response_model=CobroSalida, tags=["cobros"], dependencies=[Depends(requiere_token)])
    async def nuevo_cobro(entrada: CobroEntrada):
        try:
            cobro = await crear_cobro(ctx, entrada)
        except ErrorCobro as exc:
            raise HTTPException(exc.status_code, exc.mensaje) from exc
        return a_salida(cobro)

    @app.get("/cobros/{folio}", response_model=CobroSalida, tags=["cobros"])
    async def ver_cobro(folio: str = RutaParam(pattern=PATRON_FOLIO)):
        return a_salida(cobro_o_404(folio))

    @app.get("/cobros/{folio}/qr.svg", tags=["cobros"], response_class=Response)
    async def qr_svg(folio: str = RutaParam(pattern=PATRON_FOLIO)):
        cobro = cobro_o_404(folio)
        if not cobro.qr_string:
            raise HTTPException(404, "Este cobro no tiene QR")
        # Recomendación de Pey: corrección de errores M, negro sobre blanco, borde 4.
        buf = io.BytesIO()
        segno.make(cobro.qr_string, error="m", micro=False).save(buf, kind="svg", scale=10, border=4, dark="#000", light="#fff")
        return Response(buf.getvalue(), media_type="image/svg+xml", headers={"Cache-Control": "public, max-age=3600"})

    # ---------- productos ----------

    def productos_json() -> list[dict[str, str]]:
        return [{"nombre": r.nombre, "precio": str(r.precio)} for r in catalogo.listar(ctx.sesiones)]

    @app.get("/catalogo", include_in_schema=False)
    async def pagina_catalogo():
        return pagina(ESTATICOS / "catalogo.html")

    @app.get("/productos", tags=["productos"])
    def ver_productos():
        return productos_json()

    @app.get("/productos.xlsx", tags=["productos"], response_class=Response)
    def descargar_productos():
        return Response(
            catalogo.a_excel(catalogo.listar(ctx.sesiones)),
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": 'attachment; filename="productos.xlsx"', "Cache-Control": "no-store"},
        )

    @app.put("/productos", tags=["productos"], dependencies=[Depends(requiere_token)])
    async def subir_productos(request: Request):
        """Reemplaza la lista. El cuerpo es el archivo tal cual: Excel (.xlsx) o CSV."""
        contenido = await leer_cuerpo(request, catalogo.MAX_BYTES, "El archivo pesa más de 1 MB.")
        try:
            renglones = await run_in_threadpool(catalogo.leer_lista, contenido)
        except catalogo.ErrorLista as exc:
            raise HTTPException(422, str(exc)) from exc
        await run_in_threadpool(catalogo.guardar_lista, ctx.sesiones, renglones)
        log.info("Lista de productos actualizada: %s productos", len(renglones))
        return await run_in_threadpool(productos_json)

    @app.post("/webhooks/pey", tags=["webhooks"])
    async def webhook_pey(request: Request):
        cuerpo = await leer_cuerpo(request)  # crudo: la firma se calcula sobre estos bytes exactos
        respuesta = await recibir_webhook(ctx, cuerpo, request.headers)
        return JSONResponse(respuesta.cuerpo, status_code=respuesta.status)

    @app.post("/alexa", tags=["alexa"])
    async def alexa(request: Request):
        """Endpoint de la skill. Solo acepta peticiones firmadas por Amazon, recientes,
        de nuestra skill (ALEXA_SKILL_ID) y de nuestro usuario (ALEXA_USER_ID)."""
        if manejador_alexa is None:
            return JSONResponse({"detail": "Alexa no está configurada"}, status_code=503)
        try:
            cuerpo = (await leer_cuerpo(request)).decode("utf-8")
        except UnicodeDecodeError:
            return JSONResponse({"detail": "Petición inválida"}, status_code=400)
        try:
            # El SDK es síncrono (y descarga el certificado de Amazon): va en un hilo aparte.
            respuesta = await run_in_threadpool(manejador_alexa.verify_request_and_dispatch, dict(request.headers), cuerpo)
        except AskSdkException as exc:  # incluye VerificationException (firma/timestamp) y skill ajena
            log.warning("Alexa: petición rechazada (%s)", exc)
            return JSONResponse({"detail": "Petición de Alexa rechazada"}, status_code=400)
        return JSONResponse(respuesta)  # el SDK ya lo dejó como dict listo para JSON

    @app.get("/pantalla", include_in_schema=False)
    async def pantalla():
        return pagina(ESTATICOS / "pantalla.html")

    @app.websocket("/ws/pantalla")
    async def ws_pantalla(ws: WebSocket):
        if not await ctx.hub.conectar(ws):
            return
        try:
            await ws.send_json(mensaje_pantalla(ctx, "estado", ultimo_cobro_visible(ctx)))
            while True:
                await ws.receive_text()  # la pantalla no manda nada útil; solo mantenemos viva la conexión
        except WebSocketDisconnect:
            pass
        finally:
            ctx.hub.desconectar(ws)

    # ---------- demo pública ----------

    if settings.demo_publica:
        limite_demo = demo.LimiteDemo()

        @app.get("/demo", include_in_schema=False)
        async def pagina_demo():
            return pagina(ESTATICOS / "demo.html")

        @app.post("/demo/cobros", status_code=201, tags=["demo"])
        async def cobro_demo(request: Request):
            """Sin token a propósito: ver los límites en app/demo.py. El cuerpo se lee a mano para
            cortar peticiones enormes antes de procesarlas."""
            cuerpo = await leer_cuerpo(request, demo.MAX_CUERPO)
            try:
                entrada = demo.PedidoDemo.model_validate_json(cuerpo)
            except ValidationError as exc:
                raise HTTPException(422, "Escribe el pedido en una frase de hasta 120 letras.") from exc
            try:
                return await demo.cobrar(ctx, limite_demo, demo.visitante(request), entrada.texto)
            except ErrorCobro as exc:
                raise HTTPException(exc.status_code, exc.mensaje) from exc

    # ---------- simulador (solo PEY_MODO=simulado) ----------

    if isinstance(ctx.pey, PeyClientSimulado):
        simulador = ctx.pey

        @app.post("/simulador/pagar/{folio}", tags=["simulador"], dependencies=[Depends(requiere_token)])
        async def simular_pago(folio: str = RutaParam(pattern=PATRON_FOLIO)):
            """Dispara a mano el webhook de pago que mandaría Pey (firmado), como si el cliente pagara."""
            cobro = cobro_o_404(folio)
            if estado_efectivo(cobro) != "pendiente":
                raise HTTPException(409, f"El cobro está '{estado_efectivo(cobro)}', no 'pendiente'.")
            cuerpo, headers = simulador.armar_webhook_de_pago(
                canal=cobro.canal,
                pey_id=cobro.pey_id,
                monto=a_pesos(cobro.monto_centavos),
                concepto=cobro.concepto,
                num_ref=cobro.num_ref,
                folio=cobro.folio,
            )
            respuesta = await recibir_webhook(ctx, cuerpo, headers)
            return {"webhook": respuesta.cuerpo, "cobro": a_salida(cobro_o_404(folio))}

    return app
