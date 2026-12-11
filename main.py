from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import random
import re
import time
import unicodedata

from collections import OrderedDict
from contextlib import asynccontextmanager
from urllib.parse import quote

import httpx
from fastapi import FastAPI, HTTPException, Request


# ============================================================
# CONFIGURACION
# ============================================================

BOT_NAME = "Graya"

BOT_TOKEN = os.getenv("ANARCHY_BOT_TOKEN", "").strip()
WEBHOOK_SECRET = os.getenv("ANARCHY_WEBHOOK_SECRET", "").strip()

API_BASE = os.getenv(
    "ANARCHY_API_BASE",
    "https://api.anarchyapps.org/bot-api/v1"
).rstrip("/")

MAX_BODY_SIZE = 1024 * 1024
SIGNATURE_TOLERANCE = 300
MAX_SEEN_EVENTS = 3000
MAX_MESSAGE_LENGTH = 1900

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)s: %(message)s"
)

log = logging.getLogger("graya")

seen_events = OrderedDict()

client: httpx.AsyncClient | None = None


# ============================================================
# CONEXION CON ANARCHY
# ============================================================

@asynccontextmanager
async def lifespan(app: FastAPI):
    global client

    if not BOT_TOKEN or not WEBHOOK_SECRET:
        log.warning(
            "Faltan ANARCHY_BOT_TOKEN o ANARCHY_WEBHOOK_SECRET."
        )

    client = httpx.AsyncClient(
        timeout=httpx.Timeout(15.0)
    )

    log.info("Graya está iniciando.")

    yield

    if client:
        await client.aclose()

    log.info("Graya se ha detenido.")


app = FastAPI(
    title="Graya - Anarchy Bot",
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
    lifespan=lifespan
)


def verify_signature(
    raw_body: bytes,
    timestamp: str,
    signature: str
) -> bool:

    if not raw_body or not timestamp or not signature:
        return False

    if not timestamp.isascii() or not timestamp.isdigit():
        return False

    try:
        timestamp_number = int(timestamp)
    except ValueError:
        return False

    if abs(time.time() - timestamp_number) > SIGNATURE_TOLERANCE:
        return False

    if not signature.startswith("v1="):
        return False

    supplied_signature = signature[3:]

    if not re.fullmatch(
        r"[0-9a-fA-F]{64}",
        supplied_signature
    ):
        return False

    expected_signature = hmac.new(
        WEBHOOK_SECRET.encode("utf-8"),
        timestamp.encode("ascii") + b"." + raw_body,
        hashlib.sha256
    ).hexdigest()

    return hmac.compare_digest(
        expected_signature,
        supplied_signature.lower()
    )


async def send_message(
    thread_id: str,
    content: str,
    reply_id: str | None = None
) -> bool:

    if not client or not BOT_TOKEN or not thread_id:
        return False

     # Limpiar caracteres invisibles o de formato de menciones que Anarchy rechaza con 400
    content = "".join(
        ch for ch in str(content)
        if ch in ("\n", "\t") or ord(ch) >= 32
    )
    content = re.sub(r"[\u200b-\u200f\u202a-\u202e\u2060-\u2069\ufeff]", "", content)
    content = content.replace("@", "").strip()

    if not content:
        return False

    # Mantener un margen respecto al límite de Anarchy.
    content = content[:MAX_MESSAGE_LENGTH]

    body = {"content": content}

    if reply_id and str(reply_id).isdigit():
        body["replyMessageId"] = str(reply_id)

    url = (
        f"{API_BASE}/threads/"
        f"{quote(str(thread_id), safe='')}/messages"
    )

    try:
        response = await client.post(
            url,
            headers={
                "Authorization": f"Bot {BOT_TOKEN}",
                "Accept": "application/json"
            },
            json=body
        )

        if response.is_success:
            log.info("Mensaje enviado correctamente.")
            return True

        log.warning(
            "Anarchy rechazó el mensaje. HTTP %s",
            response.status_code
        )

        # Si falla únicamente la referencia de respuesta,
        # intentar enviar el mismo mensaje sin ella.
        if (
            response.status_code == 400
            and "replyMessageId" in body
        ):
            body.pop("replyMessageId")

            response = await client.post(
                url,
                headers={
                    "Authorization": f"Bot {BOT_TOKEN}",
                    "Accept": "application/json"
                },
                json=body
            )

            return response.is_success

        return False

    except httpx.HTTPError as exc:
        log.error(
            "Error de conexión con Anarchy: %s",
            type(exc).__name__
        )
        return False


# ============================================================
# UTILIDADES PARA LOS WEBHOOKS
# ============================================================

def get_containers(event: dict) -> list[dict]:
    """Busca los datos dentro de los posibles sobres del webhook."""

    queue = [event]
    result = []
    visited = set()

    while queue and len(result) < 16:
        current = queue.pop(0)

        if id(current) in visited:
            continue

        visited.add(id(current))
        result.append(current)

        for key in ("data", "payload", "event", "result", "item"):
            child = current.get(key)

            if isinstance(child, dict):
                queue.append(child)

    return result


def get_message_data(event: dict) -> dict:
    containers = get_containers(event)

    for container in containers:
        message = container.get("message")

        if isinstance(message, dict):
            return message

    for container in containers:
        if any(
            key in container
            for key in ("content", "text", "body", "author", "sender")
        ):
            return container

    return {}


def get_room_id(event: dict) -> str:
    for container in get_containers(event):
        for key in ("threadId", "thread_id", "roomId", "room_id"):
            value = container.get(key)

            if value is not None and str(value).strip():
                return str(value).strip()

    return ""


def get_message_id(event: dict, message: dict) -> str:
    for container in (event, message):
        for key in ("messageId", "message_id", "id"):
            value = container.get(key)

            if value is not None:
                return str(value)

    return ""


def get_author(message: dict) -> tuple[str, str]:
    author = (
        message.get("author")
        or message.get("sender")
        or message.get("user")
        or message.get("member")
        or {}
    )

    if not isinstance(author, dict):
        author = {}

    name = (
        author.get("nickname")
        or author.get("displayName")
        or author.get("display_name")
        or author.get("name")
        or message.get("nickname")
        or message.get("username")
        or "Usuario"
    )

    uid = (
        author.get("uid")
        or author.get("userId")
        or author.get("user_id")
        or author.get("id")
        or ""
    )

    return str(name), str(uid)


def normalize(text: str) -> str:
    text = unicodedata.normalize("NFKD", text.casefold())

    return "".join(
        char for char in text
        if not unicodedata.combining(char)
    )


def get_mentions(message: dict, content: str) -> list[str]:
    """Obtiene los nombres visibles de usuarios mencionados."""

    names = []

    for key in ("mentions", "mentionedUsers", "mentioned_users"):
        entries = message.get(key, [])

        if isinstance(entries, dict):
            entries = [entries]

        if not isinstance(entries, list):
            continue

        for entry in entries:
            if isinstance(entry, dict):
                name = (
                    entry.get("nickname")
                    or entry.get("displayName")
                    or entry.get("display_name")
                    or entry.get("name")
                )

                if name:
                    names.append(str(name))

    # También admite menciones escritas como @Usuario.
    visible_mentions = re.findall(
        r"@([\w.-]{1,40})",
        content
    )

    names.extend(visible_mentions)

    # Eliminar duplicados.
    return list(dict.fromkeys(names))


def detect_command(content: str):
    """Solo acepta comandos que comienzan con /."""

    match = re.match(
        r"^\s*/([a-zA-Z]+)(?:\s+(.*))?$",
        content,
        re.DOTALL
    )

    if not match:
        return None, ""

    return match.group(1).casefold(), (
        match.group(2) or ""
    ).strip()


# ============================================================
# RESPUESTAS AUTOMATICAS DE GRAYA
# ============================================================

GRAYA_REPLIES = [
    "¿Alguien me llamó? ¡Graya presente! (｡•̀ᴗ-)✧",
    "¡Holi! ¿Qué sucede? ¿Me necesitaban?",
    "¡Aquí estoy! ¿Qué quieres de mí?",
    "¿Graya? ¡Esa soy yo! ¡No me escondo!",
    "¡Dime, dime! Estoy escuchando~ (๑˃ᴗ˂)ﻭ",
    "¡Presente! ¿Qué aventura tenemos hoy?",
    "¡Ehehe! Me llamaron y vine corriendo~",
    "¡Holi holi! ¿Qué necesitas, personita? (｡•̀ᴗ-)✧",
    "¿Sí? ¿Me buscabas? ¡Ya llegué!",
    "¡Graya al rescate! Bueno... depende de qué necesites. (￣▽￣)"
]


# ============================================================
# COMANDOS DE AYUDA
# ============================================================

INTERACTIONS = {
    "kiss": {
        "name": "besar",
        "solo": [
            "se da un besito a sí mism@ frente al espejo. ¡Muak!",
            "lanza un beso al aire. ¡Muaaa!",
            "practica sus mejores besitos. ¡Qué vergüenza!"
        ],
        "target": [
            "le da un besito a {target}. ¡Muak! (๑˘ ³˘๑)",
            "se acerca y besa dulcemente a {target}.",
            "le roba un besito a {target} y sale corriendo."
        ]
    },

    "spank": {
        "name": "dar una nalgada",
        "solo": [
            "se da una palmada y se ríe de su propia tontería.",
            "hace una demostración dramática de una nalgada al aire."
        ],
        "target": [
            "le da una nalgadita juguetona a {target}. ¡POM!",
            "le da una palmada juguetona a {target} y sale corriendo. (๑>ᴗ<๑)"
        ]
    },

    "lick": {
        "name": "lamer",
        "solo": [
            "saca la lengua y hace una mueca. ¡Bleh! (๑•̀ㅁ•́๑)",
            "se lame la patita como un gatito."
        ],
        "target": [
            "le da una lamidita a {target}. ¡Qué traviesa!",
            "sorprende a {target} con una pequeña lamidita. (๑>ᴗ<๑)"
        ]
    },

    "cuddle": {
        "name": "acurrucarse",
        "solo": [
            "se envuelve en una mantita y se acurruca. (っ˘ω˘ς )",
            "busca un rinconcito calentito para dormir. Zzz~"
        ],
        "target": [
            "se acurruca junto a {target} buscando calorcito.",
            "se acomoda cómodamente junto a {target}. (´｡• ᵕ •｡`)"
        ]
    },

    "bite": {
        "name": "morder",
        "solo": [
            "muerde una almohada por aburrimiento. ¡Ñam! (๑•̀ㅁ•́๑)",
            "enseña sus dientecitos afilados. Grrrr~ "
        ],
        "target": [
            "le da un mordisquito juguetón a {target}. ¡Brr!",
            "muerde suavemente a {target} y se esconde."
        ]
    },

    "cheeks": {
        "name": "pellizcar mejillas",
        "solo": [
            "se pellizca las mejillas hasta hacer un puchero. (｡•́︿•̀｡)",
            "se estira las mejillas frente al espejo."
        ],
        "target": [
            "le pellizca suavemente las mejillas a {target}. ¡Qué ternura!",
            "toma las mejillas de {target} y las estira juguetonamente. (｡•̀ᴗ-)✧"
        ]
    },

    "feed": {
        "name": "dar de comer",
        "solo": [
            "se prepara un bocadito delicioso. ¡Ñam ñam! (๑´ڡ`๑)",
            "come felizmente su comida favorita."
        ],
        "target": [
            "le ofrece un bocadito a {target}. ¡Abre la boquita!",
            "alimenta cuidadosamente a {target}."
        ]
    },

    "handhold": {
        "name": "tomar de la mano",
        "solo": [
            "junta sus manitas y se pone nervios@.",
            "extiende su mano esperando compañía."
        ],
        "target": [
            "toma suavemente la mano de {target}.",
            "entrelaza sus dedos con los de {target}."
        ]
    },

    "hug": {
        "name": "abrazar",
        "solo": [
            "se abraza a sí mism@ con mucho cariño. (っ´▽｀)っ",
            "se da un abrazo calentito. ¡Todo estará bien!"
        ],
        "target": [
            "abraza fuertemente a {target}. ¡Achuchón!",
            "corre hacia {target} y le da un abrazo enorme."
        ]
    },

    "kick": {
        "name": "patear",
        "solo": [
            "lanza una patadita al aire. ¡Hia! (ง •̀_•́)ง",
            "practica sus patadas de combate. ¡Uno, dos! (๑•̀ㅂ•́)و"
        ],
        "target": [
            "le da una patadita juguetona a {target}. ¡HIA!",
            "lanza una patadita hacia {target} y posa orgullosamente. (￣▽￣)"
        ]
    },

    "pat": {
        "name": "acariciar la cabeza",
        "solo": [
            "se acaricia la cabecita y ronronea. Mrrp~ (ฅ'ω'ฅ)",
            "se da unas palmaditas en la cabeza."
        ],
        "target": [
            "acaricia suavemente la cabeza de {target}.",
            "le da unas palmaditas cariñosas a {target}."
        ]
    },

    "tickle": {
        "name": "hacer cosquillas",
        "solo": [
            "se hace cosquillas y termina riéndose sol@.",
            "se retuerce de risa por recordar un meme."
        ],
        "target": [
            "le hace cosquillas a {target}. ¡No te escapes!",
            "ataca los costados de {target} con cosquillas."
        ]
    },

    "cry": {
        "name": "llorar",
        "solo": [
            "se sienta en un rincón y llora dramáticamente. (╥﹏╥)",
            "se seca las lágrimas con sus manitas. (｡•́︿•̀｡)"
        ],
        "target": [
            "llora frente a {target} buscando consuelo. (╥﹏╥)",
            "se acerca a {target} con los ojitos llenos de lágrimas."
        ]
    },

    "dance": {
        "name": "bailar",
        "solo": [
            "comienza a bailar alegremente. ¡Mueve los pies!",
            "hace un bailecito improvisado. ¡Ta-dá! (ﾉ◕ヮ◕)ﾉ*:･ﾟ✧"
        ],
        "target": [
            "invita a {target} a bailar. ¡Que empiece la música! ヽ(>∀<☆)ノ",
            "baila alegremente junto a {target}."
        ]
    },

    "pout": {
        "name": "hacer puchero",
        "solo": [
            "infla sus mejillas y hace un puchero. ",
            "cruza los brazos y hace una carita adorable. (￣^￣)"
        ],
        "target": [
            "hace un puchero frente a {target}. ¡Mírame!",
            "infla sus mejillas mirando a {target}."
        ]
    },

    "wag": {
        "name": "mover la colita",
        "solo": [
            "mueve la colita de felicidad. ¡Wag wag! ฅ(＾・ω・＾ฅ)",
            "agita su colita emocionad@. "
        ],
        "target": [
            "mueve alegremente la colita al ver a {target}. ฅ(＾・ω・＾ฅ)",
            "agita su colita frente a {target}. ¡Qué emoción!"
        ]
    },

    "blush": {
        "name": "sonrojarse",
        "solo": [
            "se sonroja y esconde su carita. (⁄ ⁄•⁄ω⁄•⁄ ⁄)",
            "sus mejillas se ponen rojitas de vergüenza."
        ],
        "target": [
            "se sonroja muchísimo al mirar a {target}. ",
            "se tapa la carita al estar cerca de {target}. (〃▽〃)"
        ]
    },

    "happy": {
        "name": "estar feliz",
        "solo": [
            "da pequeños saltitos de felicidad. ¡Yay! ",
            "sonríe de oreja a oreja. ¡Hoy es un gran día!",
            "celebra dando vueltas de alegría. (ﾉ◕ヮ◕)ﾉ*:･ﾟ✧"
        ],
        "target": [
            "se alegra muchísimo de estar con {target}.",
            "sonríe felizmente junto a {target}. ヽ(>∀<☆)ノ"
        ]
    }
}


def get_help() -> str:
    lines = [
        "✦ GRAYA — LISTA DE COMANDOS ✦",
        "",
        "GENERAL",
        "/help — Mostrar todos los comandos.",
        "/ayuda — Mostrar todos los comandos.",
        "",
        "INTERACCIONES",
    ]

    for command, data in INTERACTIONS.items():
        lines.append(
            f"/{command} — {data['name']}."
        )

    lines.extend([
        "",
        "Puedes utilizar los comandos con una mención:",
        "/hug @Usuario",
        "",
        "También puedes utilizarlos sin mencionar a nadie.",
        "",
        "¡Diviértete con Graya! (｡•̀ᴗ-)✧"
    ])

    return "\n".join(lines)


# ============================================================
# PROCESAMIENTO DE MENSAJES
# ============================================================

async def process_message(event: dict):

    containers = get_containers(event)

    event_types = [
        str(container.get("type", "")).casefold()
        for container in containers
    ]

    valid_types = {
        "message",
        "message.created",
        "message_create",
        "chat.message",
        "chat.message.in",
        "chat.message.create",
        "chat.message.created",
        "message.received",
        "chat.message.received"
    }

    if not any(
        event_type in valid_types
        for event_type in event_types
    ):
        return

    message = get_message_data(event)

    content = str(
        message.get("content")
        or message.get("text")
        or message.get("body")
        or ""
    ).strip()

    if not content:
        return

    room_id = get_room_id(event)

    if not room_id:
        log.warning("Evento recibido sin thread_id.")
        return

    message_id = get_message_id(event, message)

    author_name, author_uid = get_author(message)

    # Evitar que el bot responda a sus propios mensajes.
    for container in containers:
        if container.get("isBot") is True:
            return

    # --------------------------------------------------------
    # COMANDOS
    # --------------------------------------------------------

    command, args = detect_command(content)

    if command:

        if command in ("help", "ayuda"):
            await send_message(
                room_id,
                get_help(),
                message_id
            )
            return

        if command in INTERACTIONS:

            targets = get_mentions(message, args)

            # Evitar utilizar el nombre de un usuario que no fue
            # mencionado como destinatario.
            target = targets[0] if targets else None

            action = INTERACTIONS[command]

            if target:
                response = random.choice(
                    action["target"]
                ).format(target=target)

            else:
                response = random.choice(
                    action["solo"]
                )

            await send_message(
                room_id,
                f"**{author_name}** {response}",
                message_id
            )
            return

        # No existen otros comandos.
        await send_message(
            room_id,
            "No conozco ese comando. Usa /help para ver los disponibles. (｡•́︿•̀｡)",
            message_id
        )
        return

    # --------------------------------------------------------
    # DETECCION AUTOMATICA DEL NOMBRE GRAYA
    # --------------------------------------------------------

    normalized_content = normalize(content)

    # Detectar Graya, incluso con mayúsculas o acentos.
    if re.search(
        r"(?<!\w)graya(?!\w)",
        normalized_content
    ):

        response = random.choice(GRAYA_REPLIES)

        await send_message(
            room_id,
            response,
            message_id
        )


# ============================================================
# WEBHOOK
# ============================================================

@app.get("/")
async def root():
    return {
        "name": BOT_NAME,
        "status": "online"
    }


@app.head("/")
async def root_head():
    from fastapi import Response
    return Response(status_code=200)


@app.get("/health")
async def health():
    return {
        "ok": True,
        "bot": BOT_NAME,
        "status": "online"
    }


@app.post("/webhook")
async def webhook(request: Request):

    if not WEBHOOK_SECRET:
        raise HTTPException(
            status_code=503,
            detail="Webhook secret not configured."
        )

    chunks = []
    total_size = 0

    # Leer el cuerpo sin modificarlo para verificar la firma.
    async for chunk in request.stream():

        total_size += len(chunk)

        if total_size > MAX_BODY_SIZE:
            raise HTTPException(
                status_code=413,
                detail="Webhook payload too large."
            )

        chunks.append(chunk)

    raw_body = b"".join(chunks)

    timestamp = request.headers.get(
        "X-Anarchy-Bot-Timestamp", ""
    )

    signature = request.headers.get(
        "X-Anarchy-Bot-Signature", ""
    )

    if not verify_signature(
        raw_body,
        timestamp,
        signature
    ):
        raise HTTPException(
            status_code=401,
            detail="Invalid webhook signature."
        )

    try:
        event = json.loads(raw_body)

    except (UnicodeDecodeError, json.JSONDecodeError):
        raise HTTPException(
            status_code=400,
            detail="Invalid JSON."
        )

    if not isinstance(event, dict):
        raise HTTPException(
            status_code=400,
            detail="Invalid event."
        )

    # Identificador para evitar procesar dos veces
    # el mismo evento recibido.
    event_id = (
        event.get("eventId")
        or event.get("id")
        or hashlib.sha256(raw_body).hexdigest()
    )

    event_id = str(event_id)

    now = time.monotonic()

    # Eliminar eventos antiguos.
    while seen_events:
        first_key = next(iter(seen_events))

        if now - seen_events[first_key] <= 900:
            break

        seen_events.popitem(last=False)

    if event_id in seen_events:
        return {
            "ok": True,
            "duplicate": True
        }

    seen_events[event_id] = now

    while len(seen_events) > MAX_SEEN_EVENTS:
        seen_events.popitem(last=False)

    # Procesar el evento después de verificar su firma.
    try:
        await process_message(event)

    except Exception:
        log.exception(
            "Error procesando un evento de Anarchy."
        )

    return {"ok": True}


@app.post("/")
async def webhook_root(request: Request):
    return await webhook(request)
