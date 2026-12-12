# Caja de voz

"Alexa, dile a mi cajero que cobre 200 pesos a Juan" → cobro CoDi con [Pey](https://docs.pey.mx) → QR grande en pantalla o notificación push al celular → comprobante cuando paga.

Proyecto para el Hackatón México 2026 (CoDi + API de Pey).

## Estado

- **Etapa 1 (lista):** API de cobros, webhook de Pey firmado e idempotente, pantalla en vivo por WebSocket, modo simulado.
- **Etapa 2 (lista):** skill de Alexa (`POST /alexa`) con confirmación por código.

## Correr en local (Windows / PowerShell)

```powershell
py -3.13 -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements-dev.txt
copy .env.example .env      # y llena CAJA_API_TOKEN
uvicorn app.main:create_app --factory --reload
```

- Pantalla: http://127.0.0.1:8000/pantalla
- Documentación interactiva: http://127.0.0.1:8000/docs
- Pruebas: `pytest`

## Endpoints

| Método | Ruta | Qué hace | Token |
|---|---|---|---|
| POST | `/cobros` | Crea un cobro (`canal`: `qr` o `push`) | Sí |
| GET | `/cobros/{folio}` | Estado del cobro | No |
| GET | `/cobros/{folio}/qr.svg` | Imagen del QR | No |
| POST | `/webhooks/pey` | Recibe pagos de Pey (firma Standard Webhooks, idempotente por `webhook-id`) | Firma |
| GET | `/pantalla` | Pantalla de la caja (WebSocket `/ws/pantalla`) | No |
| GET | `/catalogo` | Página para ver y subir la lista de productos | No |
| GET | `/productos`, `/productos.xlsx` | Lista actual, en JSON o Excel | No |
| PUT | `/productos` | Reemplaza la lista (el cuerpo es el Excel o CSV) | Sí |
| GET | `/demo` | Demo pública sin Alexa: se escribe el pedido y sale un QR de $1 | No |
| POST | `/demo/cobros` | Crea el cobro de la demo (monto fijo, con límites) | No |
| GET | `/salud` | Chequeo de vida | No |
| POST | `/simulador/pagar/{folio}` | Solo en modo simulado: dispara el webhook de pago | Sí |
| POST | `/alexa` | Skill de Alexa (firma y timestamp de Amazon, skill ID y userId propios) | Firma de Amazon |

El token va en el header `Authorization: Bearer <CAJA_API_TOKEN>`.

## Modos de Pey

`PEY_MODO=simulado` (por defecto) no toca internet ni dinero. `PEY_MODO=real` llama a `https://api.pey.mx`, que **es producción** (Pey no tiene sandbox): todo cobro mayor a `PEY_MAX_PESOS` (por defecto `0.01`) se rechaza antes de llamar a Pey.

## Alexa

Conversación:

> **Tú:** Alexa, dile a mi cajero que cobre doscientos pesos a Juan
> **Alexa:** Para cobrar 200 pesos a Juan, dime tu código de confirmación.
> **Tú:** cuatro ocho dos uno
> **Alexa:** Listo. Cobro de 200 pesos a Juan, folio Y K R 8 V 5. El código QR ya está en la pantalla.

También: "Alexa, pregúntale a mi cajero si ya pagó Juan".

Reglas:
- `CobrarIntent` **no cobra**: valida el monto (mayor a 0 y hasta `MONTO_MAXIMO_VOZ_PESOS`) y lo guarda pendiente en la sesión.
- `CodigoIntent` compara el código contra `ALEXA_CODIGO_HASH` (PBKDF2; el código nunca se guarda en texto). Dos códigos incorrectos cancelan el cobro. Además, 5 fallos en 15 minutos bloquean los cobros por voz.
- Solo se aceptan peticiones firmadas por Amazon, con timestamp reciente, de la skill `ALEXA_SKILL_ID` y del usuario `ALEXA_USER_ID`.

Configurarla:
1. En la [consola de Alexa](https://developer.amazon.com/alexa/console/ask) crea una skill *Custom*, idioma *Spanish (MX)*, hospedaje propio (*Provision your own*).
2. En *Interaction Model > JSON Editor* pega [`alexa/modelo-interaccion-es-MX.json`](alexa/modelo-interaccion-es-MX.json) y dale *Build*.
3. En *Endpoint* elige *HTTPS* y pon `https://<tu-servidor>/alexa`. Debe ser HTTPS público (Render, o un túnel en local).
4. Genera el hash de tu código con `python -m app.alexa.codigo` y llena las variables `ALEXA_*` de `.env.example`.
5. Tu `userId` sale en la pestaña *Test* de la consola, en el JSON de entrada (`session.user.userId`).

## Productos y precios

Cada negocio sube su lista y cobra por nombre, sin decir el precio:

> **Tú:** Alexa, dile a mi cajero que cobre un café latte al cliente
> **Alexa:** Café latte, 20 pesos. Para cobrar 20 pesos, dime tu código de confirmación.

- En `/catalogo` se ve la lista y se sube un Excel (`.xlsx`) o CSV con dos columnas: **Producto** y **Precio**. Subirla pide el `CAJA_API_TOKEN` y reemplaza la lista completa. `/productos.xlsx` descarga la actual.
- La lista vive en la base de datos. Mientras no subas una, se usa el ejemplo de [`datos/productos.csv`](datos/productos.csv).
- Se puede pedir cantidad ("cobra tres conchas a Juan") y no importan acentos ni plurales. Si el nombre es ambiguo ("café"), Alexa pregunta cuál.
- Un pedido puede llevar varios productos: "cobra un café latte y un sándwich de pavo" (hasta tres por frase). Antes de decir el código se pueden sumar más: "agrega una concha".
- Al abrir la skill ("Alexa, abre mi cajero"), Alexa aprende los primeros 100 productos de la lista. Para que también los reconozca mejor en una sola frase, agrégalos al tipo `PRODUCTO` del modelo de voz.
- El total debe caber en `MONTO_MAXIMO_VOZ_PESOS` y, en modo real, en `PEY_MAX_PESOS`.

## Demo pública

`/demo` deja probar la caja sin Alexa: se escribe (o se dicta) "cobra un café latte y una concha", se entiende con el mismo código que usa la skill y sale un QR CoDi real. El cobro siempre es de **1 peso**, aunque el pedido sume más. Los cobros de la demo tienen folio `DM-` y no aparecen en la pantalla del negocio. Límites: 6 por visitante cada 10 minutos y 200 al día. `DEMO_PUBLICA=false` la apaga.

## Desplegar en Render

El archivo [`render.yaml`](render.yaml) crea todo: la app (plan gratis, región Virginia) y una base Postgres sin acceso desde internet.

1. Sube el repo a GitHub.
2. En Render: **New > Blueprint**, elige el repo y acepta. Te pedirá los valores marcados como secretos (`PEY_*`, `ALEXA_*`); mientras estés en modo simulado y sin skill, déjalos vacíos.
3. Cuando termine, abre `https://<tu-app>.onrender.com/salud`: debe decir `"base_de_datos": "ok"`.
4. El `CAJA_API_TOKEN` lo genera Render: cópialo de *Environment* en el dashboard.
5. Alexa: en *Endpoint* pon `https://<tu-app>.onrender.com/alexa` y en el tipo de certificado elige *My development endpoint is a sub-domain of a domain that has a wildcard certificate from a certificate authority*.
6. Pey (cuando tengas la API key): en el portal configura el webhook a `https://<tu-app>.onrender.com/webhooks/pey`.

Límites del plan gratis:
- La app se duerme tras 15 minutos sin tráfico y tarda ~1 minuto en despertar; Alexa espera solo unos segundos. **Antes de usar la voz, abre `/pantalla`**: sus mensajes por WebSocket la mantienen despierta.
- La base gratis expira 30 días después de creada.

## Seguridad

- Secretos solo en `.env` (ignorado por git). Nada de CLABEs ni datos bancarios en el repo.
- De los webhooks de Pey solo se guardan tipo, identificadores, monto y fecha; nunca la CLABE ni datos de quien paga.
- La clave de rastreo y la transacción salen enmascaradas (`••••1234`): la pantalla es pública.
- Las páginas mandan CSP y cabeceras de seguridad, y las peticiones tienen límite de tamaño. En modo real, `/docs` no se publica.
- Los teléfonos se muestran enmascarados (`******1234`).
