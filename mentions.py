"""
Sistema de menciones de Graya.

Usa los UID (identificadores únicos de Anarchy) para reconocer a los usuarios.
La lógica interna nunca depende de nombres visibles; los nombres solo se
extraen de los metadatos para mostrarlos en el texto final.

Orden de identificación del destinatario:
  1. Mención explícita (metadatos estructurados `message.mentions`).
  2. Reply (se obtiene el autor del mensaje citado).
  3. Sin destinatario identificable -> el comando no se ejecuta.

Si hay ambigüedad (varias personas distintas mencionadas, UID inválido o
mensaje citado ilegible) se devuelve un estado de error y NO se adivina nada.
"""
from __future__ import annotations

import logging
import re
import unicodedata
import uuid
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Optional

log = logging.getLogger("graya.mentions")

# Formato del nombre. Vacío = texto plano (lo más seguro para la API).
# Si quieres negrita y la app la soporta, usa "[B]" y "[/B]".
BOLD_OPEN = ""
BOLD_CLOSE = ""

# False = se eliminan emojis/símbolos fuera del plano básico (U+10000+), que
# algunas APIs rechazan. Ponlo en True si compruebas que Anarchy los acepta.
ALLOW_EMOJI = False

# Estados de la resolución
OK = "ok"                  # destinatario identificado sin dudas
NONE = "none"              # no hay mención ni reply
AMBIGUOUS = "ambiguous"    # varias personas distintas o datos contradictorios
INVALID = "invalid"        # hay mención/reply pero no se pudo validar el UID

# Caché UID -> nombre visible (solo coincidencias EXACTAS por UID, jamás parciales).
_NAME_CACHE: "OrderedDict[str, str]" = OrderedDict()
_NAME_CACHE_MAX = 5000


# --------------------------------------------------------------------------- #
# Modelos
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class Person:
    uid: str
    name: str

    @property
    def tag(self) -> str:
        """Nombre visible real, en negrita."""
        return f"{BOLD_OPEN}{clean_name(self.name)}{BOLD_CLOSE}"


@dataclass(frozen=True)
class Resolution:
    author: Optional[Person]
    recipient: Optional[Person]
    status: str
    source: Optional[str] = None  # "mention" | "reply" | None


FetchMessage = Callable[[str, str], Awaitable[Optional[dict]]]


# --------------------------------------------------------------------------- #
# Utilidades
# --------------------------------------------------------------------------- #
def clean_name(name: Any) -> str:
    """Limpia un nombre para insertarlo dentro de negritas."""
    if not isinstance(name, str):
        return ""
    name = name.replace("*", "").replace("\r", " ").replace("\n", " ")
    name = re.sub(r"\s+", " ", name).strip()
    return name[:64]


def normalize_uid(uid: Any) -> Optional[str]:
    """Devuelve el UID normalizado o None si es nulo/inválido."""
    if not isinstance(uid, str):
        return None
    try:
        parsed = uuid.UUID(uid.strip())
    except (ValueError, AttributeError):
        return None
    if parsed.int == 0:
        return None
    return str(parsed)


def remember(uid: Any, name: Any) -> None:
    """Guarda el nombre visible visto en un evento, indexado por UID exacto."""
    norm = normalize_uid(uid)
    nm = clean_name(name)
    if not norm or not nm:
        return
    _NAME_CACHE[norm] = nm
    _NAME_CACHE.move_to_end(norm)
    while len(_NAME_CACHE) > _NAME_CACHE_MAX:
        _NAME_CACHE.popitem(last=False)


def make_person(uid: Any, name: Any) -> Optional[Person]:
    """Construye una Person validando el UID. Sin nombre real -> None."""
    norm = normalize_uid(uid)
    if not norm:
        return None
    nm = clean_name(name)
    if nm:
        remember(norm, nm)
    else:
        nm = _NAME_CACHE.get(norm, "")
    if not nm:
        return None
    return Person(uid=norm, name=nm)


def person_from_user(user: Any) -> Optional[Person]:
    """Para objetos `{uid, nickname}` de autores o de eventos `interaction`."""
    if not isinstance(user, dict):
        return None
    return make_person(user.get("uid"), user.get("nickname"))


def _first(source: Any, keys: tuple) -> Any:
    if not isinstance(source, dict):
        return None
    for key in keys:
        value = source.get(key)
        if value:
            return value
    return None


def _person_from_mention(entry: Any) -> Optional[Person]:
    """
    Interpreta una entrada de `message.mentions`. Anarchy no documenta el
    formato exacto, así que se aceptan las variantes razonables:
    {"uid", "nickname"}, {"userId", "name"}, {"user": {...}} o un UID suelto.
    """
    if isinstance(entry, str):
        return make_person(entry, None)
    if not isinstance(entry, dict):
        return None
    inner = entry.get("user") if isinstance(entry.get("user"), dict) else None
    uid = _first(inner, ("uid", "userId", "id")) or _first(entry, ("uid", "userId", "id"))
    name = (
        _first(inner, ("nickname", "name", "displayName", "username"))
        or _first(entry, ("nickname", "name", "displayName", "username"))
    )
    return make_person(uid, name)


def _reply_id(msg: dict) -> Optional[str]:
    rid = msg.get("replyMessageId")
    if not rid and isinstance(msg.get("replyMessage"), dict):
        rid = msg["replyMessage"].get("messageId")
    return str(rid) if rid else None


# --------------------------------------------------------------------------- #
# Resolución centralizada
# --------------------------------------------------------------------------- #
async def resolve(
    event: dict,
    fetch_message: FetchMessage,
    *,
    bot: Optional[Person] = None,
    need_recipient: bool = True,
) -> Resolution:
    """
    Recibe el evento `message` de Anarchy y devuelve autor y destinatario
    (UID + nombre visible). `fetch_message(thread_id, message_id)` debe devolver
    el mensaje citado (dict) o None.
    """
    msg = event.get("message") if isinstance(event.get("message"), dict) else {}
    author = person_from_user(msg.get("author"))
    if author is None:
        return Resolution(None, None, INVALID)
    if not need_recipient:
        return Resolution(author, None, NONE)

    # 1) Mención explícita
    entries = msg.get("mentions")
    if isinstance(entries, list) and entries:
        found: dict[str, Person] = {}
        invalid = False
        for entry in entries:
            person = _person_from_mention(entry)
            if person is None:
                invalid = True
            else:
                found[person.uid] = person
        if len(found) == 1 and not invalid:
            return Resolution(author, next(iter(found.values())), OK, "mention")
        if found:
            return Resolution(author, None, AMBIGUOUS, "mention")
        return Resolution(author, None, INVALID, "mention")

    # 2) Reply
    reply_id = _reply_id(msg)
    if not reply_id:
        return Resolution(author, None, NONE)

    data: Any = None
    inline = msg.get("replyMessage")
    if isinstance(inline, dict) and isinstance(inline.get("author"), dict):
        data = inline
    else:
        try:
            data = await fetch_message(str(event.get("threadId") or ""), reply_id)
        except Exception:
            data = None
    if not isinstance(data, dict):
        return Resolution(author, None, INVALID, "reply")

    if data.get("own") is True:  # el mensaje citado es del propio bot
        if bot is not None:
            return Resolution(author, bot, OK, "reply")
        return Resolution(author, None, INVALID, "reply")

    recipient = person_from_user(data.get("author"))
    if recipient is None:
        return Resolution(author, None, INVALID, "reply")
    return Resolution(author, recipient, OK, "reply")
