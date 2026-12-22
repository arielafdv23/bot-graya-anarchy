"""
Graya - bot para Anarchy (https://api.anarchyapps.org/developers/bots).

Recibe eventos por webhook firmado (HMAC-SHA256) y responde con la API
/bot-api/v1. Pensado para un Web Service gratuito de Render.

Variables de entorno:
  ANARCHY_BOT_TOKEN        token del bot (anb_...)
  ANARCHY_WEBHOOK_SECRET   secreto del webhook

Inicio local / Render:  python main.py   (o: uvicorn main:app --host 0.0.0.0 --port $PORT)
Webhook en Anarchy:     https://TU-SERVICIO.onrender.com/webhook
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import os
import random
import re
import time
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, Optional

import httpx
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

import mentions
from mentions import Person
import identity
import ai

# --------------------------------------------------------------------------- #
# Filtro de longitud de mensajes
# --------------------------------------------------------------------------- #
def split_ai_response(response: str, limit: int = 250) -> list[str]:
    """
    Divide una respuesta larga procurando no separar
    oraciones ni palabras.
    """
    response = response.strip()

    if len(response) <= limit:
        return [response]

    # Buscar primero el último cierre de oración disponible.
    cut = -1

    for match in re.finditer(r'[.!?…](?:["\')\]]*)\s+', response[:limit]):
        cut = match.end()

    # Si no hay un punto adecuado, buscar el último espacio.
    if cut == -1:
        cut = response.rfind(" ", 0, limit)

    # Caso excepcional: texto sin espacios.
    if cut <= 0:
        cut = limit

    first = response[:cut].strip()
    second = response[cut:].strip()

    return [part for part in (first, second) if part]

async def send_ai_response(thread_id: str, response: str):
    parts = split_ai_response(response, limit=250)

    for index, part in enumerate(parts):
        if index > 0:
            await asyncio.sleep(1)

        await client.send(thread_id, part)
      
# --------------------------------------------------------------------------- #
# Configuración
# --------------------------------------------------------------------------- #
BOT_TOKEN = os.getenv("ANARCHY_BOT_TOKEN", "").strip()
WEBHOOK_SECRET = os.getenv("ANARCHY_WEBHOOK_SECRET", "").strip()

API_BASE = "https://api.anarchyapps.org/bot-api/v1"
PREFIX = "!"
MAX_BODY_BYTES = 1_000_000       # límite de la API: 1 MB
SIGNATURE_TOLERANCE = 300        # segundos (5 min, como exige Anarchy)
DEDUP_TTL = 15 * 60              # segundos
PENDING_TTL = 15 * 60            # tiempo que los botones esperan respuesta

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("graya")

# --------------------------------------------------------------------------- #
# Textos
# --------------------------------------------------------------------------- #

# Comandos con destinatario: botones Aceptar/Rechazar.
# {a} = autor, {r} = destinatario.
INTERACTIVE: dict[str, dict] = {
    "hug": {
        "ask": "{r}, {a} quiere darte un abrazo, ¿aceptas?",
        "accept": [
            "{r} abraza a {a} de vuelta.",
            "{a} y {r} se dan un fuerte abrazo.",
        ],
        "reject": "{r} esquiva el abrazo de {a}.",
    },
    "kiss": {
        "ask": "{r}, {a} quiere darte un beso, ¿aceptas?",
        "accept": [
            "{r} se besa de vuelta con {a}.",
            "{a} y {r} se dan un dulce beso.",
        ],
        "reject": "{r} aparta la cara y rechaza el beso de {a}.",
    },
    "cuddle": {
        "ask": "{r}, {a} quiere acurrucarse contigo, ¿aceptas?",
        "accept": [
            "{a} se recuesta junto a {r}.",
            "{r} se acurruca junto a {a}.",
        ],
        "reject": "{r} prefiere mantener su espacio y no se acurruca con {a}.",
    },
    "pat": {
        "ask": "{r}, {a} quiere acariciar tu cabeza, ¿aceptas?",
        "accept": [
            "{a} acaricia suavemente la cabeza de {r}.",
            "{r} deja que lo acaricien y acaricia a {a} de vuelta.",
        ],
        "reject": "{r} aparta la cabeza para que {a} no lo toque.",
    },
    "handhold": {
        "ask": "{r}, {a} quiere tomar tu mano, ¿aceptas?",
        "accept": [
            "{a} agarra la mano de {r}.",
            "{r} entrelaza sus dedos y toma la mano de {a} también.",
        ],
        "reject": "{r} esconde sus manos para no tomar la de {a}.",
    },
    "feed": {
        "ask": "{r}, {a} quiere darte de comer, ¿aceptas?",
        "accept": [
            "{a} comparte su comida con {r}.",
            "{r} acepta el bocado y alimenta a {a} de vuelta.",
        ],
        "reject": "{r} cierra la boca y rechaza la comida de {a}.",
    },
    "cheeks": {
        "ask": "{r}, {a} quiere pellizcar tus mejillas, ¿aceptas?",
        "accept": [
            "{a} juega con las mejillas de {r}.",
            "{r} deja que {a} le pellizque las mejillas y hace lo mismo de vuelta.",
        ],
        "reject": "{r} se cubre la cara para que {a} no le toque las mejillas.",
    },
    "tickle": {
        "ask": "{r}, {a} quiere hacerte cosquillas, ¿aceptas?",
        "accept": [
            "{a} le hace cosquillas a {r} hasta hacerlo reír.",
            "{r} aguanta la risa y le hace cosquillas a {a} de vuelta.",
        ],
        "reject": "{r} escapa rápidamente antes de que {a} le haga cosquillas.",
    },
    "bite": {
        "ask": "{r}, {a} quiere darte un mordisco, ¿aceptas?",
        "accept": [
            "{a} le da un mordisco a {r}.",
            "{r} se deja morder y muerde de vuelta a {a}.",
        ],
        "reject": "{r} se aleja rápido para no ser mordido por {a}.",
    },
    "spank": {
        "ask": "{r}, {a} quiere darte una nalgada, ¿aceptas?",
        "accept": [
            "{a} le da una nalgada a {r}.",
            "{r} recibe la nalgada de {a} sin quejarse.",
        ],
        "reject": "{r} le da un golpe en la cabeza a {a} por sinvergüenza.",
    },
    "kick": {
        "ask": "{r}, {a} intenta darte una patada, ¿te dejas?",
        "accept": [
            "{a} le da una patada a {r}.",
            "{r} recibe de lleno la patada de {a}.",
        ],
        "reject": "{r} esquiva el ataque y patea a {a} de vuelta.",
    },
  
    "lick": {
        "ask": "{r}, {a} quiere lamerte, ¿aceptas?",
        "accept": [
            "{a} le pasa la lengua a {r}.",
            "{r} lame a {a} de vuelta.",
        ],
        "reject": "{r} se aparta rápidamente para que {a} no lo lama.",
    },
    "spray": {
        "ask": "{r}, {a} quiere rociarte, ¿aceptas?",
        "accept": [
            "{a} rocía a {r}.",
            "{r} rocía a {a} de vuelta.",
        ],
        "reject": "{r} esquiva el chorro y evita que {a} lo rocíe.",
    },
    "angry": {
        "ask": "{r}, {a} está furioso contigo, ¿cómo reaccionas?",
        "accept": [
            "{a} está furioso con {r}.",
            "{a} le muestra todo su enojo a {r}.",
        ],
        "reject": "{r} ignora por completo la rabieta de {a}.",
    },
}

# Respuestas cuando se usa un comando sin mencionar a nadie.
# Las listas permiten elegir una frase al azar.
SOLO: dict[str, Any] = {
    "hug": "{a} abraza una almohada.",
    "cuddle": [
        "{a} se acurruca con una almohada.",
        "{a} se acurruca con el bot.",
    ],
    "pat": "{a} se acaricia a sí mismo.",
    "feed": "El bot alimenta a {a}.",
    "cheeks": "El bot pellizca las mejillas de {a}.",
    "tickle": "El bot le hace cosquillas a {a}.",
    "bite": "El bot muerde a {a}.",
    "spank": "El bot nalguea a {a}.",
    "blush": "{a} se sonroja.",
    "dance": "{a} está bailando.",
    "pout": "{a} hace puchero.",
    "cry": "{a} está llorando.",
    "wag": "{a} mueve la cola.",
    "happy": "{a} está feliz.",
    "sad": "{a} está triste.",
    "angry": "{a} se enoja.",
    "lick": "El bot lame a {a}.",
    "spray": "El bot rocía a {a}.",
}

# Respuestas cuando el autor se menciona a sí mismo.
SELF_MESSAGES: dict[str, str] = {
    "hug": "{a}, no puedes abrazarte a ti mismo, busca a alguien más.",
    "kiss": "{a}, no puedes besarte a ti mismo, busca a alguien más.",
    "cuddle": "{a}, no puedes acurrucarte contigo mismo, busca a alguien más.",
    "pat": "{a} se acaricia a sí mismo.",
    "handhold": "{a}, no puedes tomarte de la mano a ti mismo, menciona a alguien más.",
    "feed": "{a}, no puedes alimentarte a ti mismo, busca a alguien más.",
    "cheeks": "{a}, no te pellizques las mejillas tú mismo, busca a alguien más.",
    "tickle": "{a}, es imposible hacerse cosquillas a uno mismo, busca a alguien más.",
    "bite": "{a}, no te muerdas a ti mismo, ¿por qué harías eso? Busca a alguien más.",
    "spank": "{a}, eso sería raro...",
    "kick": "{a}, no puedes darte una patada a ti mismo, busca a alguien más.",
    "angry": "{a}, no puedes enojarte contigo mismo, busca a alguien más.",  
    "lick": "{a}, no puedes lamerte a ti mismo, busca a alguien más.",
    "spray": "{a}, no puedes rociarte a ti mismo, busca a alguien más.",
}

# Comandos individuales: ignoran menciones y respuestas a mensajes.
INDIVIDUAL = {"blush", "dance", "pout", "cry", "wag", "happy", "sad"}

HELP_TEXT = (
    "[Bc]❄  ⏜ ꒰ Lista de Comandos ꒱\n"
    "[c]   ──  El Ojo de las Grayas.\n\n"
    "[cB]︶ ·̩͙⏝ ͝   ୨ ꒰ Descripción: ꒱ ୧   ͝ ⏝ ·̩͙︶ ͝\n"
    "¡Hola! Aquí tienes la guía rápida para interactuar en el chat con el bot.\n\n"
    "── .✦ㅤPrefijo actual: !\n\n"
    "¿Por qué se usa?: El prefijo ! le indica al bot que el mensaje es una instrucción para él y no una charla normal del chat. "
    "Escríbelo siempre pegado al nombre del comando (ejemplo: !hug @usuario)\n\n"
    "[B]𓏲 ๋࣭ ࣪ ˖🌨ㅤ—ㅤ Roleplay  !!\n"
    "Usa estos comandos para expresar emociones o interactuar con otros miembros del servidor.\n\n"
    "── .✦   Expresiones:\n"
    "﹙!blush﹚﹙!dance ﹚﹙!pout﹚\n" 
    "﹙!cry﹚﹙!wag﹚﹙!happy﹚ \n"
    "﹙!sad ﹚\n\n"
    "── .✦ㅤ Interacciones:\n"
    "﹙!hug﹚ ﹙!cuddle﹚ ﹙!pat﹚ ﹙!feed﹚\n"
    "﹙!cheeks﹚﹙!tickle﹚ ﹙!bite﹚\n"
    "﹙!spank﹚﹙!angry﹚ ﹙!lick﹚\n"
    "﹙!spray﹚﹙!kiss﹚﹙!handhold﹚\n"
    "﹙!kick﹚"
)

MSG_NO_TARGET = "{a}, menciona a alguien o responde a su mensaje para usar {cmd}."
MSG_AMBIGUOUS = "{a}, no pude saber con certeza a quién te refieres. Menciona a una sola persona o responde a su mensaje."
MSG_INVALID = "{a}, no pude identificar a esa persona. Intenta mencionarla de nuevo o responde a su mensaje."
MSG_BOT = "{a}, ¡qué lindo detalle! Pero yo solo soy un bot; mejor inténtalo con una persona 💜"

COMMANDS = set(INTERACTIVE) | INDIVIDUAL | {"help", "ayuda"}

COMMAND_RE = re.compile(r"^\s*" + re.escape(PREFIX) + r"([^\W\d_]+)", re.UNICODE)

BUTTONS = [
    {"id": "accept", "label": "Aceptar"},
    {"id": "reject", "label": "Rechazar"},
]

# --------------------------------------------------------------------------- #
# Verificación del webhook
# --------------------------------------------------------------------------- #
def verify_webhook(raw_body: bytes, headers) -> Optional[dict]:
    """Valida timestamp y firma HMAC-SHA256 (`timestamp.cuerpo`). None = rechazar."""
    ts = headers.get("x-anarchy-bot-timestamp", "")
    sig = headers.get("x-anarchy-bot-signature", "")
    if not ts.isdigit() or not sig.startswith("v1="):
        return None
    if abs(time.time() - int(ts)) > SIGNATURE_TOLERANCE:
        return None
    expected = hmac.new(
        WEBHOOK_SECRET.encode(), ts.encode() + b"." + raw_body, hashlib.sha256
    ).hexdigest()
    got = sig[3:]
    if len(got) != len(expected) or not hmac.compare_digest(got, expected):
        return None
    try:
        data = json.loads(raw_body)
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


# --------------------------------------------------------------------------- #
# Cliente de la API de Anarchy
# --------------------------------------------------------------------------- #
class AnarchyClient:
    def __init__(self) -> None:
        self.http: Optional[httpx.AsyncClient] = None
        self.bot: Optional[Person] = None
        self._last_me_try = 0.0

    async def start(self) -> None:
        self.http = httpx.AsyncClient(
            base_url=API_BASE,
            headers={"Authorization": f"Bot {BOT_TOKEN}"},
            timeout=httpx.Timeout(15.0),
        )

    async def close(self) -> None:
        if self.http:
            await self.http.aclose()

    async def _request(self, method: str, path: str, *, body: Optional[dict] = None,
                       headers: Optional[dict] = None) -> httpx.Response:
        assert self.http is not None
        last_exc: Optional[Exception] = None
        for attempt in range(3):
            try:
                resp = await self.http.request(method, path, json=body, headers=headers)
            except httpx.HTTPError as exc:
                last_exc = exc
                await asyncio.sleep(1 + attempt)
                continue
            if resp.status_code in (429, 503) and attempt < 2:
                try:
                    wait = float(resp.headers.get("Retry-After", "2"))
                except ValueError:
                    wait = 2.0
                await asyncio.sleep(min(max(wait, 1.0), 10.0))
                continue
            return resp
        raise last_exc or RuntimeError("request failed")

    @staticmethod
    def _json(resp: httpx.Response) -> dict:
        try:
            data = resp.json()
            return data if isinstance(data, dict) else {}
        except ValueError:
            return {}

    async def refresh_bot(self, force: bool = False) -> None:
        """GET /me: obtiene el UID y nombre del propio bot."""
        now = time.time()
        if self.bot and not force:
            return
        if now - self._last_me_try < 30 and not force:
            return
        self._last_me_try = now
        try:
            resp = await self._request("GET", "/me")
            if resp.status_code == 200:
                bot = self._json(resp).get("bot") or {}
                person = mentions.make_person(bot.get("uid"), bot.get("name"))
                if person:
                    self.bot = person
                    log.info("Bot autenticado: %s (uid=%s)", person.name, person.uid)
            else:
                log.error("GET /me falló (%s): %s", resp.status_code, resp.text[:200])
        except Exception:
            log.exception("No se pudo consultar /me")

    async def send(self, thread_id: str, content: str, *, buttons: Optional[list] = None,
                   reply_to: Optional[str] = None) -> Optional[dict]:
        content = mentions.strip_unprintable(content, keep_newlines=True)[:2000].strip()
        if not content:
            log.warning("Mensaje vacío tras limpiar caracteres; no se envía.")
            return None
        body: dict[str, Any] = {"content": content}
        if buttons:
            body["buttons"] = buttons
        if reply_to:
            body["replyMessageId"] = str(reply_to)
        resp = await self._request(
            "POST", f"/threads/{thread_id}/messages", body=body,
            headers={"Idempotency-Key": uuid.uuid4().hex},
        )
        data = self._json(resp)
        if resp.status_code >= 400:
            log.warning(
                "No se pudo enviar (HTTP %s) error=%s message=%s field=%s content=%r",
                resp.status_code, data.get("anarchy:error"), data.get("anarchy:message"),
                data.get("anarchy:field"), content,
            )
            return None
        return data.get("message")

    async def get_message(self, thread_id: str, message_id: str) -> Optional[dict]:
        resp = await self._request("GET", f"/threads/{thread_id}/messages/{message_id}")
        if resp.status_code != 200:
            return None
        return self._json(resp).get("message")

    async def remove_buttons(self, thread_id: str, message_id: str) -> None:
        try:
            resp = await self._request(
                "PATCH", f"/threads/{thread_id}/messages/{message_id}",
                body={"removeButtons": True},
            )
            if resp.status_code >= 400:
                log.warning("No se pudieron quitar los botones (%s)", resp.status_code)
        except Exception:
            log.exception("Error quitando botones")


client = AnarchyClient()


# --------------------------------------------------------------------------- #
# Estado en memoria
# --------------------------------------------------------------------------- #
@dataclass
class Pending:
    kind: str
    thread_id: str
    author: Person
    recipient: Person
    created: float


PENDING: dict[str, Pending] = {}   # messageId del mensaje con botones -> solicitud
SEEN: dict[str, float] = {}        # eventId -> timestamp (deduplicación)
TASKS: set[asyncio.Task] = set()


def purge_state() -> None:
    now = time.time()
    for key in [k for k, t in SEEN.items() if now - t > DEDUP_TTL]:
        SEEN.pop(key, None)
    for key in [k for k, p in PENDING.items() if now - p.created > PENDING_TTL]:
        PENDING.pop(key, None)
    while len(PENDING) > 2000:
        PENDING.pop(next(iter(PENDING)), None)


def is_bot(person: Person) -> bool:
    return client.bot is not None and person.uid == client.bot.uid


def is_graya_mentioned(msg: dict) -> bool:
    """Comprueba mentions de Anarchy usando el UID real del bot."""
    if client.bot is None:
        return False

    entries = msg.get("mentions")
    if not isinstance(entries, list):
        return False

    for entry in entries:
        uid, _ = mentions._extract_uid_name(entry)
        if mentions.normalize_uid(uid) == client.bot.uid:
            return True

    return False


async def is_reply_to_graya(ev: dict) -> bool:
    """Detecta replies al bot usando metadatos o el mensaje citado."""
    if client.bot is None:
        return False

    msg = ev.get("message")
    if not isinstance(msg, dict):
        return False

    # Reply inline con autor disponible.
    for key in ("replyMessage", "replyAuthor"):
        data = msg.get(key)

        if isinstance(data, dict):
            author = data.get("author") if isinstance(data.get("author"), dict) else data
            person = mentions.person_from_user(author)

            if person and person.uid == client.bot.uid:
                return True

    # Reply identificado mediante ID.
    reply_id = mentions._reply_id(msg)
    if not reply_id:
        return False

    try:
        quoted = await client.get_message(
            str(ev.get("threadId") or ""),
            reply_id,
        )
    except Exception:
        quoted = None

    if not isinstance(quoted, dict):
        return False

    if quoted.get("own") is True:
        return True

    person = mentions.person_from_user(quoted.get("author"))
    return person is not None and person.uid == client.bot.uid


async def handle_graya_ai(ev: dict, msg: dict) -> bool:
    """Procesa una llamada a Graya. True si la IA respondió."""
    content = str(msg.get("content") or "").strip()

    direct_call = identity.extract_call(content)
    tagged = is_graya_mentioned(msg)
    replied = await is_reply_to_graya(ev)

    if not (tagged or replied or direct_call is not None):
        return False

    # Si fue una mención o reply, conserva el texto original.
    # Si fue llamada por nombre, elimina el vocativo.
    prompt = direct_call if direct_call is not None else content

    if not prompt.strip():
        prompt = "Hola, Graya."

    author = mentions.person_from_user(msg.get("author"))
    if author is None:
        return False

    thread_id = str(ev.get("threadId") or "")
    session_key = f"{thread_id}:{author.uid}"

    answer = await ai.ask(prompt, session_key=session_key)

    if answer:
        if len(answer) > 250:
            answer = await ai.shorten(answer)

        await client.send(thread_id, answer)
  
# --------------------------------------------------------------------------- #
# Lógica de comandos
# --------------------------------------------------------------------------- #
def parse_command(content: str) -> Optional[str]:
    match = COMMAND_RE.match(content)
    return match.group(1).lower() if match else None


def unresolved_text(cmd: str, res: mentions.Resolution) -> str:
    a = res.author.tag  # type: ignore[union-attr]
    if res.status == mentions.AMBIGUOUS:
        return MSG_AMBIGUOUS.format(a=a)
    if res.status == mentions.INVALID:
        return MSG_INVALID.format(a=a)
    return MSG_NO_TARGET.format(a=a, cmd=f"{PREFIX}{cmd}")


async def ask_with_buttons(thread_id: str, kind: str, spec: dict, a: Person, r: Person) -> None:
    text = spec["ask"].format(a=a.tag, r=r.tag)
    sent = await client.send(thread_id, text, buttons=BUTTONS)
    if sent and sent.get("messageId"):
        purge_state()
        PENDING[str(sent["messageId"])] = Pending(kind, thread_id, a, r, time.time())



async def run_command(thread_id: str, cmd: str, res: mentions.Resolution) -> None:
    a = res.author
    assert a is not None

    if cmd in ("help", "ayuda"):
        await client.send(thread_id, HELP_TEXT)
        return

    # Comandos individuales: no necesitan destinatario.
    if cmd in INDIVIDUAL:
        template = SOLO[cmd]
        if isinstance(template, list):
            template = random.choice(template)
        await client.send(thread_id, template.format(a=a.tag))
        return

    recipient = res.recipient

    # Si no se pudo resolver una mención por ambigüedad o error,
    # no debemos tratarla como si el comando se hubiera usado solo.
    if res.status in (mentions.AMBIGUOUS, mentions.INVALID):
        await client.send(thread_id, unresolved_text(cmd, res))
        return

    # Comando usado sin mencionar a nadie.
    if recipient is None:
        if cmd in SOLO:
            template = SOLO[cmd]
            if isinstance(template, list):
                template = random.choice(template)
            await client.send(thread_id, template.format(a=a.tag))
        else:
            await client.send(
                thread_id,
                MSG_NO_TARGET.format(a=a.tag, cmd=f"{PREFIX}{cmd}")
            )
        return

    # El autor se mencionó a sí mismo.
    if recipient.uid == a.uid:
        message = SELF_MESSAGES.get(cmd, MSG_SELF)
        await client.send(thread_id, message.format(a=a.tag))
        return

    # Evita solicitudes dirigidas al propio bot.
    if is_bot(recipient):
        await client.send(thread_id, MSG_BOT.format(a=a.tag))
        return

    # Solicitud interactiva con botones.
    if res.status != mentions.OK:
        await client.send(thread_id, unresolved_text(cmd, res))
        return

    await ask_with_buttons(thread_id, cmd, INTERACTIVE[cmd], a, recipient)

async def on_message(ev: dict) -> None:
    msg = ev.get("message")
    if not isinstance(msg, dict):
        return
    thread_id = str(ev.get("threadId") or "")
    content = (msg.get("content") or "").strip()
    if not thread_id or not content:
        return

    cmd = parse_command(content)
    greet = False
    if cmd is not None:
        if cmd not in COMMANDS:
            return
    else:
        # Cachear el nombre del autor aunque no esté llamando al bot.
        mentions.person_from_user(msg.get("author"))

        if client.bot is None:
          await client.refresh_bot()

        await handle_graya_ai(ev, msg)
        return

    if client.bot is None:
        await client.refresh_bot()

    res = await mentions.resolve(
        ev, client.get_message, bot=client.bot,
                need_recipient=(
    cmd is not None
    and cmd not in INDIVIDUAL
    and cmd not in ("help", "ayuda")
),
    )
    if res.author is None or is_bot(res.author):
        return
    assert cmd is not None
    await run_command(thread_id, cmd, res)


async def on_interaction(ev: dict) -> None:
    user = ev.get("user") if isinstance(ev.get("user"), dict) else {}
    uid = mentions.normalize_uid(user.get("uid"))
    mentions.remember(uid, user.get("nickname"))
    message_id = str(ev.get("messageId") or "")
    button = ev.get("buttonId")
    pend = PENDING.get(message_id)
    if pend is None or uid is None or button not in ("accept", "reject"):
        return
    if str(ev.get("threadId") or "") != pend.thread_id:
        return
    if uid != pend.recipient.uid:  # solo el destinatario puede responder
        return
    if time.time() - pend.created > PENDING_TTL:
        PENDING.pop(message_id, None)
        await client.remove_buttons(pend.thread_id, message_id)
        return

    PENDING.pop(message_id, None)  # sin await antes: evita doble ejecución
    await client.remove_buttons(pend.thread_id, message_id)

    spec = DANCE if pend.kind == "dance" else INTERACTIVE[pend.kind]
    template = random.choice(spec["accept"]) if button == "accept" else spec["reject"]
    text = template.format(a=pend.author.tag, r=pend.recipient.tag)
    await client.send(pend.thread_id, text, reply_to=message_id)


async def process_event(ev: dict) -> None:
    try:
        kind = ev.get("type")
        if kind == "message":
            await on_message(ev)
        elif kind == "interaction":
            await on_interaction(ev)
        # message.edited, room.*, thread.*, ping... se ignoran a propósito
    except Exception:
        log.exception("Error procesando evento %s", ev.get("eventId"))


# --------------------------------------------------------------------------- #
# Servidor web (mantiene activo el Web Service de Render)
# --------------------------------------------------------------------------- #
@asynccontextmanager
async def lifespan(_: FastAPI):
    if not BOT_TOKEN or not WEBHOOK_SECRET:
        raise RuntimeError("Faltan ANARCHY_BOT_TOKEN y/o ANARCHY_WEBHOOK_SECRET")
    await client.start()
    await client.refresh_bot(force=True)
    log.info("Graya lista.")
    yield
    await client.close()
    await ai.close()


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


@app.api_route("/", methods=["GET", "HEAD"])
@app.api_route("/health", methods=["GET", "HEAD"])
async def health() -> dict:
    return {"status": "ok", "bot": "Graya"}


@app.post("/webhook")
@app.post("/")
async def webhook(request: Request):
    raw = await request.body()
    if len(raw) > MAX_BODY_BYTES:
        return JSONResponse({"error": "payload_too_large"}, status_code=413)
    ev = verify_webhook(raw, request.headers)
    if ev is None:
        return JSONResponse({"error": "invalid_signature"}, status_code=401)

    event_id = ev.get("eventId")
    if event_id:
        if event_id in SEEN:
            return {"ok": True, "duplicate": True}
        SEEN[str(event_id)] = time.time()

    # Anarchy exige responder 2xx en menos de 5 s: se procesa en segundo plano.
    task = asyncio.create_task(process_event(ev))
    TASKS.add(task)
    task.add_done_callback(TASKS.discard)
    return {"ok": True}


if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=int(os.getenv("PORT", "10000")))
