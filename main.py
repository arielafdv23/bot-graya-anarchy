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
from typing import Any

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, Response


# ============================================================
# CONFIGURACION
# ============================================================

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("graya")

BOT_TOKEN = os.getenv("ANARCHY_BOT_TOKEN", "").strip()
WEBHOOK_SECRET = os.getenv("ANARCHY_WEBHOOK_SECRET", "").strip()
API_BASE = os.getenv(
    "ANARCHY_API_BASE",
    "https://api.anarchyapps.org/bot-api/v1"
).rstrip("/")

SIGNATURE_TOLERANCE = 300
MAX_BODY_SIZE = 1024 * 1024
PENDING_TTL = 600
MAX_PENDING = 1000

app = FastAPI(title="Graya Anarchy Bot")

client: httpx.AsyncClient | None = None

# Las solicitudes pendientes se guardan en memoria.
# Se pierden si Render reinicia el servicio.
pending_interactions: dict[tuple[str, str], dict[str, Any]] = {}

seen_events: dict[str, float] = {}


# ============================================================
# LIMPIEZA DE TEXTO
# ============================================================

EMOJI_PATTERN = re.compile(
    "["
    "\U0001F000-\U0001FAFF"
    "\U00002600-\U000027BF"
    "\U0000FE00-\U0000FE0F"
    "\U0001F1E6-\U0001F1FF"
    "\U0000200D"
    "]+",
    flags=re.UNICODE,
)


def clean_text(value: Any) -> str:
    """Elimina emojis y caracteres de control invisibles."""
    text = str(value or "")
    result = []

    for char in text:
        category = unicodedata.category(char)

        if char == "\n":
            result.append(char)
            continue

        if ord(char) < 32 or category in {"Cc", "Cf", "Cs"}:
            continue

        result.append(char)

    text = "".join(result)
    text = EMOJI_PATTERN.sub("", text)
    return text.strip()


def retry_clean_text(value: Any) -> str:
    """Limpieza adicional para mensajes rechazados por Anarchy."""
    text = str(value or "")
    result = []

    for char in text:
        category = unicodedata.category(char)

        if char == "\n":
            result.append(char)
        elif category not in {"Cc", "Cf", "Cs", "Co", "Cn"}:
            result.append(char)

    return EMOJI_PATTERN.sub("", "".join(result)).strip()


def display_name(value: Any) -> str:
    """Conserva nombres Unicode como kanjis, fuentes y otros alfabetos."""
    text = str(value or "")
    result = []

    for char in text:
        category = unicodedata.category(char)
        if char in "\r\n" or category in {"Cc", "Cs"}:
            continue
        result.append(char)

    return "".join(result).strip()[:80] or "Usuario"


# ============================================================
# LECTURA DE EVENTOS DE ANARCHY
# ============================================================

def get_containers(event: dict) -> list[dict]:
    """Obtiene contenedores habituales y anidados de los webhooks."""
    result = []
    queue = [event]
    visited = set()

    while queue:
        current = queue.pop(0)

        if not isinstance(current, dict):
            continue

        identity = id(current)
        if identity in visited:
            continue

        visited.add(identity)
        result.append(current)

        for key in (
            "data", "payload", "event", "result", "item",
            "interaction", "chat", "message", "author", "sender",
            "user", "member", "from", "participant", "account",
        ):
            value = current.get(key)
            if isinstance(value, dict):
                queue.append(value)
            elif isinstance(value, list):
                queue.extend(item for item in value if isinstance(item, dict))

    return result


def get_message_data(event: dict) -> dict:
    for container in get_containers(event):
        message = container.get("message")
        if isinstance(message, dict):
            return message

    return event


def get_value(containers: list[dict], *keys: str) -> str:
    for container in containers:
        for key in keys:
            value = container.get(key)
            if value is not None and str(value).strip():
                return str(value).strip()

    return ""


def get_room_id(event: dict) -> str:
    return get_value(
        get_containers(event),
        "threadId",
        "thread_id",
        "roomId",
        "room_id",
    )


def get_message_id(event: dict) -> str:
    return get_value(
        get_containers(event),
        "messageId",
        "message_id",
    )


def get_author(message: dict, event: dict | None = None) -> tuple[str, str]:
    """
    Busca al autor en el mensaje y en los contenedores del webhook.
    Conserva los nombres Unicode sin normalizarlos.
    """
    containers = [message]
    if isinstance(event, dict):
        containers.extend(get_containers(event))

    author_keys = (
    "author", "sender", "user", "member",
    "from", "participant", "account",
    "host", "owner", "leader", "creator",
)

    for container in containers:
        for key in author_keys:
            author = container.get(key)
            if not isinstance(author, dict):
                continue

            uid = (
                author.get("uid")
                or author.get("userId")
                or author.get("user_id")
                or author.get("id")
                or ""
            )
            name = (
                author.get("nickname")
                or author.get("displayName")
                or author.get("display_name")
                or author.get("username")
                or author.get("name")
                or ""
            )

            if uid or name:
                return str(uid).strip(), display_name(name or "Usuario")

    # Algunos webhooks entregan los datos del autor directamente en message.
    uid = (
        message.get("authorUid")
        or message.get("author_uid")
        or message.get("senderUid")
        or message.get("sender_uid")
        or ""
    )
    name = (
        message.get("authorName")
        or message.get("author_name")
        or message.get("senderName")
        or message.get("sender_name")
        or message.get("nickname")
        or message.get("displayName")
        or message.get("display_name")
        or ""
    )
    return str(uid).strip(), display_name(name or "Usuario")


# ============================================================
# DETECCION DE MENCIONES
# ============================================================

def get_mentions(message: dict, args: str) -> dict[str, str] | None:
    """
    Busca primero menciones verificadas de Anarchy.

    Si no existen, utiliza TODO el texto de args como destinatario.
    Acepta espacios, fuentes Unicode, kanjis, árabe y otros símbolos.

    Un nombre escrito no equivale a un UID verificado.
    """

    for field in ("mentions", "mentionedUsers", "mentioned_users"):
        mentions = message.get(field)

        if isinstance(mentions, dict):
            mentions = mentions.get("users", [])

        if not isinstance(mentions, list):
            continue

        for mention in mentions:
            if isinstance(mention, str):
                # Una cadena en mentions puede ser un UID nativo.
                uid = mention.strip()
                if uid:
                    return {"uid": uid, "name": "Usuario"}

            if not isinstance(mention, dict):
                continue

            nested_user = mention.get("user")
            if isinstance(nested_user, dict):
                mention = nested_user

            uid = (
                mention.get("uid")
                or mention.get("userId")
                or mention.get("user_id")
                or mention.get("id")
                or ""
            )

            name = (
                mention.get("nickname")
                or mention.get("displayName")
                or mention.get("display_name")
                or mention.get("name")
                or ""
            )

            if uid or name:
                return {
                    "uid": str(uid).strip(),
                    "name": display_name(name or "Usuario"),
                }

    # No se encontró una mención estructurada.
    raw = str(args or "").strip()

    if not raw:
        return None

    # Acepta etiquetas como <@123456> o <@!123456>.
    tagged = re.fullmatch(r"<@!?([^>]+)>", raw)

    if tagged:
        uid = tagged.group(1).strip()
        if uid:
            return {"uid": uid, "name": "Usuario"}

    # Quita únicamente el @ inicial.
    if raw.startswith("@"):
        raw = raw[1:]

    raw = raw.strip()

    if not raw:
        return None

    # No se utiliza regex \w: se conserva el nombre completo.
    return {
        "uid": "",
        "name": display_name(raw),
    }


# ============================================================
# CONEXION Y ENVIO A ANARCHY
# ============================================================

def get_client() -> httpx.AsyncClient:
    if client is None:
        raise RuntimeError("El cliente HTTP todavía no está iniciado.")
    return client


async def post_anarchy(
    thread_id: str,
    payload: dict,
) -> tuple[int, dict]:
    response = await get_client().post(
        f"{API_BASE}/threads/{thread_id}/messages",
        json=payload,
        headers={
            "Authorization": f"Bot {BOT_TOKEN}",
            "Content-Type": "application/json",
        },
    )

    try:
        data = response.json()
    except Exception:
        data = {}

    return response.status_code, data if isinstance(data, dict) else {}


def extract_sent_message_id(data: dict) -> str:
    containers = get_containers(data)

    return get_value(
        containers,
        "messageId",
        "message_id",
        "id",
    )


async def send_message(
    thread_id: str,
    content: str,
    reply_id: str | None = None,
    buttons: list[dict] | None = None,
    return_message_id: bool = False,
):
    """
    Envía mensajes a Anarchy.

    Mantiene replyMessageId cuando es válido.
    Si recibe HTTP 400, prueba versiones progresivamente más limpias.
    En solicitudes interactivas, nunca elimina los botones al reintentar.
    """

    if not thread_id:
        return None if return_message_id else False

    original = clean_text(content)

    if not original:
        original = "No hay contenido para mostrar."

    base_payload: dict[str, Any] = {
        "content": original,
    }

    if reply_id and str(reply_id).isdigit():
        base_payload["replyMessageId"] = str(reply_id)

    if buttons:
        base_payload["buttons"] = buttons

    attempts: list[dict] = [dict(base_payload)]

    # Primer reintento: eliminar caracteres especiales invisibles.
    cleaned_payload = dict(base_payload)
    cleaned_payload["content"] = retry_clean_text(original)

    if cleaned_payload != attempts[-1]:
        attempts.append(cleaned_payload)

    # Segundo reintento: eliminar la referencia al mensaje original.
    no_reply_payload = dict(cleaned_payload)
    no_reply_payload.pop("replyMessageId", None)

    if no_reply_payload != attempts[-1]:
        attempts.append(no_reply_payload)

    # Para mensajes normales se permite un fallback genérico.
    # Para solicitudes con botones, jamás se convierten en texto plano.
    if not buttons:
        fallback_payload = {
            "content": "No fue posible mostrar el mensaje original.",
        }

        if fallback_payload not in attempts:
            attempts.append(fallback_payload)

    for index, payload in enumerate(attempts):
        try:
            status, data = await post_anarchy(thread_id, payload)

            if 200 <= status < 300:
                message_id = extract_sent_message_id(data)

                if return_message_id:
                    return message_id or None

                return True

            if status != 400:
                log.error("Anarchy rechazó el mensaje. HTTP %s", status)
                break

            log.warning(
                "Anarchy respondió HTTP 400. Reintentando envío (%s/%s).",
                index + 1,
                len(attempts),
            )

        except httpx.HTTPError as exc:
            log.error("Error de conexión con Anarchy: %s", type(exc).__name__)
            break

    return None if return_message_id else False


# ============================================================
# COMANDOS Y RESPUESTAS
# ============================================================

INTERACTIONS = {
    "kiss": {
        "aliases": ["kiss", "besar", "beso"],
        "texts": [
            "{author} le da un beso a {target}.",
            "{author} se acerca y besa a {target}.",
            "{author} le da un tierno beso a {target}.",
        ],
    },
    "spank": {
        "aliases": ["spank", "nalguear", "nalgada"],
        "texts": [
            "{author} le da una nalgada a {target}.",
            "{author} sorprende a {target} con una nalgada.",
        ],
    },
    "lick": {
        "aliases": ["lick", "lamer"],
        "texts": [
            "{author} lame a {target}.",
            "{author} le da una lamida a {target}.",
        ],
    },
    "cuddle": {
        "aliases": ["cuddle", "acurrucar"],
        "texts": [
            "{author} se acurruca junto a {target}.",
            "{author} se queda abrazad@ a {target}.",
        ],
    },
    "bite": {
        "aliases": ["bite", "morder"],
        "texts": [
            "{author} le da un mordisco a {target}.",
            "{author} muerde suavemente a {target}.",
        ],
    },
    "cheeks": {
        "aliases": ["cheeks", "cachetes"],
        "texts": [
            "{author} le pellizca los cachetes a {target}.",
            "{author} acaricia los cachetes de {target}.",
        ],
    },
    "feed": {
        "aliases": ["feed", "alimentar"],
        "texts": [
            "{author} le ofrece comida a {target}.",
            "{author} alimenta a {target}.",
        ],
    },
    "handhold": {
        "aliases": ["handhold", "tomarmano", "mano"],
        "texts": [
            "{author} toma la mano de {target}.",
            "{author} entrelaza su mano con la de {target}.",
        ],
    },
    "hug": {
        "aliases": ["hug", "abrazar", "abrazo"],
        "texts": [
            "{author} abraza a {target}.",
            "{author} le da un fuerte abrazo a {target}.",
        ],
    },
    "kick": {
        "aliases": ["kick", "patear", "patada"],
        "texts": [
            "{author} le da una patada a {target}.",
            "{author} intenta darle una patada a {target}.",
        ],
    },
    "pat": {
        "aliases": ["pat", "acariciar", "caricia"],
        "texts": [
            "{author} acaricia la cabeza de {target}.",
            "{author} le da unas palmaditas a {target}.",
        ],
    },
    "tickle": {
        "aliases": ["tickle", "cosquillas"],
        "texts": [
            "{author} le hace cosquillas a {target}.",
            "{author} intenta hacer reír a {target} con cosquillas.",
        ],
    },
    "cry": {
        "aliases": ["cry", "llorar"],
        "texts": [
            "{author} comienza a llorar.",
            "{author} no puede contener las lágrimas.",
        ],
    },
    "dance": {
        "aliases": ["dance", "bailar"],
        "texts": [
            "{author} comienza a bailar.",
            "{author} se pone a bailar alegremente.",
        ],
    },
    "pout": {
        "aliases": ["pout", "puchero"],
        "texts": [
            "{author} hace un puchero.",
            "{author} cruza los brazos y hace un puchero.",
        ],
    },
    "wag": {
        "aliases": ["wag", "cola"],
        "texts": [
            "{author} mueve la cola alegremente.",
            "{author} no puede dejar de mover la cola.",
        ],
    },
    "blush": {
        "aliases": ["blush", "sonrojar"],
        "texts": [
            "{author} se sonroja.",
            "{author} intenta ocultar su sonrojo.",
        ],
    },
    "happy": {
        "aliases": ["happy", "feliz"],
        "texts": [
            "{author} se siente muy feliz.",
            "{author} sonríe con alegría.",
        ],
    },
}


COMMANDS = {}

for action, information in INTERACTIONS.items():
    for alias in information["aliases"]:
        COMMANDS[alias] = action


def get_command(content: str) -> tuple[str, str] | None:
    match = re.match(
        r"^\s*/([^\s]+)(?:\s+(.*))?$",
        content,
        flags=re.DOTALL,
    )

    if not match:
        return None

    command = match.group(1).casefold()
    args = match.group(2) or ""

    return command, args


def make_interaction_text(
    action: str,
    author: str,
    target: str | None = None,
) -> str:
    template = random.choice(INTERACTIONS[action]["texts"])

    return clean_text(
        template.format(
            author=display_name(author),
            target=display_name(target) if target else "",
        )
    )


def get_help() -> str:
    return (
        "GRAYA - COMANDOS\n\n"
        "Interacciones:\n"
        "/kiss - Besar\n"
        "/spank - Dar una nalgada\n"
        "/lick - Lamer\n"
        "/cuddle - Acurrucarse\n"
        "/bite - Morder\n"
        "/cheeks - Acariciar los cachetes\n"
        "/feed - Alimentar\n"
        "/handhold - Tomar de la mano\n"
        "/hug - Abrazar\n"
        "/kick - Dar una patada\n"
        "/pat - Acariciar\n"
        "/tickle - Hacer cosquillas\n"
        "/cry - Llorar\n"
        "/dance - Bailar\n"
        "/pout - Hacer un puchero\n"
        "/wag - Mover la cola\n"
        "/blush - Sonrojarse\n"
        "/happy - Estar feliz\n\n"
        "También puedes usar /ayuda."
    )


# ============================================================
# SOLICITUDES DE INTERACCION
# ============================================================

def clean_pending():
    now = time.monotonic()

    for key, session in list(pending_interactions.items()):
        if session.get("expires_at", 0) <= now:
            pending_interactions.pop(key, None)

    while len(pending_interactions) > MAX_PENDING:
        oldest = min(
            pending_interactions,
            key=lambda key: pending_interactions[key].get("created_at", 0),
        )
        pending_interactions.pop(oldest, None)


async def create_interaction_request(
    room_id: str,
    message: dict,
    source_message_id: str,
    author_uid: str,
    author_name: str,
    target: dict,
    action: str,
):
    target_uid = str(target.get("uid") or "").strip()
    target_name = display_name(target.get("name"))

    # Sin UID no existe una forma segura de verificar quién pulsa el botón.
    if not target_uid:
        await send_message(
            room_id,
            (
                f"No puedo verificar la cuenta de {target_name}. "
                "Para enviar una solicitud, utiliza una mención real de Anarchy "
                "o una etiqueta de usuario con su ID."
            ),
            reply_id=source_message_id,
        )
        return

    response_text = make_interaction_text(
        action,
        author_name,
        target_name,
    )

    buttons = [
        {"id": "social_accept", "label": "ACEPTAR"},
        {"id": "social_reject", "label": "RECHAZAR"},
    ]

    prompt = (
        f"{author_name} quiere realizar la interacción "
        f"'{action}' contigo, {target_name}. "
        "¿Aceptas?"
    )

    prompt_id = await send_message(
        room_id,
        prompt,
        reply_id=source_message_id,
        buttons=buttons,
        return_message_id=True,
    )

    if not prompt_id:
        await send_message(
            room_id,
            "No pude publicar la solicitud de interacción.",
            reply_id=source_message_id,
        )
        return

    clean_pending()

    pending_interactions[(room_id, str(prompt_id))] = {
        "author_uid": str(author_uid),
        "author_name": display_name(author_name),
        "target_uid": target_uid,
        "target_name": target_name,
        "action": action,
        "response": response_text,
        "created_at": time.monotonic(),
        "expires_at": time.monotonic() + PENDING_TTL,
    }


def get_interaction_actor(event: dict) -> str:
    """
    Solo acepta una identidad UID explícita del usuario que pulsó.
    No autoriza mediante nickname ni mediante un ID genérico.
    """
    for container in get_containers(event):
        user = container.get("user")
        if not isinstance(user, dict):
            user = container.get("actor")
        if not isinstance(user, dict):
            user = container.get("member")

        if isinstance(user, dict):
            uid = user.get("uid") or user.get("userId") or user.get("user_id")
            if uid:
                return str(uid).strip()

    return ""


async def handle_interaction(event: dict):
    containers = get_containers(event)

    room_id = get_room_id(event)
    message_id = get_message_id(event)

    button_id = get_value(
        containers,
        "buttonId",
        "button_id",
    )

    if not room_id or not message_id:
        return

    key = (room_id, message_id)
    session = pending_interactions.get(key)

    if not session:
        return

    if session.get("expires_at", 0) <= time.monotonic():
        pending_interactions.pop(key, None)
        return

    actor_uid = get_interaction_actor(event)

    # Solamente el destinatario original puede decidir.
    if not actor_uid or actor_uid != session["target_uid"]:
        log.warning(
            "Se ignoró una interacción pulsada por una cuenta no autorizada."
        )
        return

    if button_id not in {"social_accept", "social_reject"}:
        return

    # Se consume antes de enviar la respuesta para evitar duplicados.
    pending_interactions.pop(key, None)

    if button_id == "social_accept":
        result = session["response"]
    else:
        result = (
            f"{session['target_name']} rechazó la interacción de "
            f"{session['author_name']}."
        )

    await send_message(
        room_id,
        result,
        reply_id=message_id,
    )


# ============================================================
# PROCESAMIENTO DE MENSAJES
# ============================================================

async def process_message(event: dict):
    containers = get_containers(event)

    event_type = get_value(
        containers, "type", "eventType", "event_type"
    ).casefold()

    if event_type in {"interaction", "chat.interaction", "interaction.created"}:
        await handle_interaction(event)
        return

    if event_type not in {
        "message",
        "message.created",
        "message_create",
        "chat.message",
        "chat.message.in",
        "chat.message.create",
        "chat.message.created",
        "message.received",
        "chat.message.received",
    }:
        return

    room_id = get_room_id(event)
    message = get_message_data(event)

    if not room_id:
        return

    author_uid, author_name = get_author(message, event)

    # Se permite procesar comandos de un autor cuyo webhook no incluya UID.
    # Las acciones que requieren consentimiento siguen exigiendo UID verificable.
    if not author_uid and author_name == "Usuario":
        return

    if message.get("isBot") is True:
        return

    content = str(
        message.get("content")
        or message.get("text")
        or message.get("body")
        or ""
    )

    if not content.strip():
        return

    source_message_id = get_message_id(event)

    # Comandos.
    command_data = get_command(content)

    if command_data:
        command, args = command_data

        if command in {"help", "ayuda"}:
            await send_message(
                room_id,
                get_help(),
                reply_id=source_message_id,
            )
            return

        action = COMMANDS.get(command)

        if action:
            target = get_mentions(message, args)

            if target:
                await create_interaction_request(
                    room_id=room_id,
                    message=message,
                    source_message_id=source_message_id,
                    author_uid=author_uid,
                    author_name=author_name,
                    target=target,
                    action=action,
                )
                return

            # Sin destinatario, la acción se ejecuta directamente.
            response = make_interaction_text(
                action,
                author_name,
            )

            await send_message(
                room_id,
                response,
                reply_id=source_message_id,
            )
            return

    # Respuesta automática cuando mencionan a Graya.
    normalized = content.casefold()

    if re.search(r"(?<!\w)graya(?!\w)", normalized):
        await send_message(
            room_id,
            f"Hola, {author_name}. Soy Graya. ¿En qué puedo ayudarte?",
            reply_id=source_message_id,
        )


# ============================================================
# SEGURIDAD DEL WEBHOOK
# ============================================================

def verify_signature(
    raw: bytes,
    timestamp: str,
    signature: str,
) -> bool:
    if not WEBHOOK_SECRET or not raw or not timestamp or not signature:
        return False

    if not timestamp.isascii() or not timestamp.isdigit():
        return False

    try:
        stamp = int(timestamp)
    except ValueError:
        return False

    if abs(time.time() - stamp) > SIGNATURE_TOLERANCE:
        return False

    supplied = signature.strip()

    if supplied.startswith("v1="):
        supplied = supplied[3:]

    if not re.fullmatch(r"[0-9a-fA-F]{64}", supplied):
        return False

    expected = hmac.new(
        WEBHOOK_SECRET.encode("utf-8"),
        timestamp.encode("ascii") + b"." + raw,
        hashlib.sha256,
    ).hexdigest()

    return hmac.compare_digest(expected, supplied.lower())


# ============================================================
# FASTAPI
# ============================================================

@app.on_event("startup")
async def startup():
    global client

    if not BOT_TOKEN:
        log.warning("ANARCHY_BOT_TOKEN no está configurado.")

    if not WEBHOOK_SECRET:
        log.warning("ANARCHY_WEBHOOK_SECRET no está configurado.")

    client = httpx.AsyncClient(
        timeout=httpx.Timeout(15.0),
        follow_redirects=False,
    )


@app.on_event("shutdown")
async def shutdown():
    global client

    if client is not None:
        await client.aclose()
        client = None


@app.get("/")
async def root():
    return {
        "name": "Graya",
        "status": "online",
    }


@app.head("/")
async def root_head():
    return Response(status_code=200)


@app.get("/health")
async def health():
    return {
        "ok": True,
        "bot": "Graya",
        "status": "online",
    }


@app.head("/health")
async def health_head():
    return Response(status_code=200)


async def receive_webhook(request: Request):
    if not WEBHOOK_SECRET:
        raise HTTPException(
            status_code=503,
            detail="Webhook secret no configurado.",
        )

    chunks = []
    total = 0

    async for chunk in request.stream():
        total += len(chunk)

        if total > MAX_BODY_SIZE:
            raise HTTPException(
                status_code=413,
                detail="Webhook demasiado grande.",
            )

        chunks.append(chunk)

    raw = b"".join(chunks)

    timestamp = request.headers.get(
        "X-Anarchy-Bot-Timestamp",
        "",
    )

    signature = request.headers.get(
        "X-Anarchy-Bot-Signature",
        "",
    )

    if not verify_signature(raw, timestamp, signature):
        raise HTTPException(
            status_code=401,
            detail="Firma del webhook inválida.",
        )

    try:
        event = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise HTTPException(
            status_code=400,
            detail="JSON inválido.",
        )

    if not isinstance(event, dict):
        raise HTTPException(
            status_code=400,
            detail="El evento debe ser un objeto JSON.",
        )

    event_id = get_value(
        get_containers(event),
        "eventId",
        "event_id",
    )

    if not event_id:
        event_id = hashlib.sha256(raw).hexdigest()

    now = time.monotonic()

    # Limpieza de eventos duplicados antiguos.
    for key, created in list(seen_events.items()):
        if now - created > 900:
            seen_events.pop(key, None)

    if event_id in seen_events:
        return {"ok": True, "duplicate": True}

    seen_events[event_id] = now

    try:
        await process_message(event)
    except Exception:
        log.exception("Error procesando un evento de Anarchy.")

    return {"ok": True}


@app.post("/webhook")
async def webhook(request: Request):
    return await receive_webhook(request)


@app.post("/")
async def webhook_root(request: Request):
    return await receive_webhook(request)
