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
        """Nombre visible real (con el formato de BOLD_OPEN/BOLD_CLOSE)."""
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
_INVISIBLE_CODEPOINTS = {
    0x034F, 0x115F, 0x1160, 0x17B4, 0x17B5, 0x180E, 0x2800,
    0x3164, 0xFFA0, 0xFFFC, 0xFFFD,
}


def strip_unprintable(text: Any, *, keep_newlines: bool = False) -> str:
    """
    Quita caracteres de control, invisibles y símbolos raros que la API de
    Anarchy puede rechazar. Normaliza con NFKC (los nicknames "decorados" con
    letras matemáticas o de ancho completo pasan a letras normales).
    """
    if not isinstance(text, str):
        return ""
    text = unicodedata.normalize("NFKC", text)
    out = []
    for ch in text:
        if ch == "\n":
            out.append("\n" if keep_newlines else " ")
            continue
        if ch in "\r\t":
            out.append(" ")
            continue
        cp = ord(ch)
        cat = unicodedata.category(ch)
        if cat in ("Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp") or cp in _INVISIBLE_CODEPOINTS:
            continue
        if cat == "Zs":
            out.append(" ")
            continue
        if not ALLOW_EMOJI and (cp > 0xFFFF or 0xFE00 <= cp <= 0xFE0F):
            continue
        out.append(ch)
    result = "".join(out)
    result = re.sub(r"[ ]{2,}", " ", result)
    if keep_newlines:
        result = re.sub(r" ?\n ?", "\n", result)
        result = re.sub(r"\n{3,}", "\n\n", result)
    return result.strip()


def clean_name(name: Any) -> str:
    """Limpia un nombre visible para insertarlo en un mensaje."""
    name = strip_unprintable(name)
    name = re.sub(r"[*\[\]]", "", name)  # evita choques con negritas/etiquetas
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


def make_person(uid: Any, name: Any, fallback_name: Any = None) -> Optional[Person]:
    """
    Construye una Person validando el UID. Orden para el nombre:
    1) el que trae el evento, 2) caché por UID exacto, 3) fallback (no se cachea).
    Sin nombre real -> None.
    """
    norm = normalize_uid(uid)
    if not norm:
        return None
    nm = clean_name(name)
    if nm:
        remember(norm, nm)
    else:
        nm = _NAME_CACHE.get(norm, "") or clean_name(fallback_name)
    if not nm:
        return None
    return Person(uid=norm, name=nm)


def person_from_user(user: Any) -> Optional[Person]:
    """Para objetos de autores o de eventos `interaction` (`{uid, nickname}`)."""
    if not isinstance(user, dict):
        return None
    return _person_from_mention(user)


_UID_KEYS = ("uid", "userId", "user_id", "id")
_NAME_KEYS = ("nickname", "nick", "name", "displayName", "display_name",
              "username", "userName", "label", "text", "mention")
_NESTED_KEYS = ("user", "userProfile", "profile", "account", "member", "author")


def _first(source: Any, keys: tuple) -> Optional[str]:
    """Primer valor de texto no vacío entre las claves dadas."""
    if not isinstance(source, dict):
        return None
    for key in keys:
        value = source.get(key)
        if isinstance(value, str) and value.strip():
            return value
    return None


def _extract_uid_name(entry: Any) -> tuple:
    """Saca (uid, nombre) de una entrada, aunque venga anidada o sea solo un UID."""
    if isinstance(entry, str):
        return entry, None
    if not isinstance(entry, dict):
        return None, None
    layers = [entry] + [entry[k] for k in _NESTED_KEYS if isinstance(entry.get(k), dict)]
    uid = name = None
    for layer in layers:
        uid = uid or _first(layer, _UID_KEYS)
        name = name or _first(layer, _NAME_KEYS)
    if isinstance(name, str):
        name = name.strip().lstrip("@")
    return uid, name


def _name_from_text(content: Any) -> str:
    """
    ÚLTIMO recurso, solo para mostrar el nombre: si el texto tiene un único "@",
    toma las (máx. 2) palabras que le siguen. La identidad sigue siendo el UID.
    """
    if not isinstance(content, str) or content.count("@") != 1:
        return ""
    rest = content.split("@", 1)[1].split("\n", 1)[0]
    return clean_name(" ".join(rest.split()[:2]))[:32]


def _person_from_mention(entry: Any, content: Any = "") -> Optional[Person]:
    """
    Interpreta una entrada de `message.mentions` (formato no documentado: se
    aceptan `{uid, nickname}`, `{user: {...}}`, otras claves comunes o un UID
    suelto). Si trae un UID válido pero sin nombre, usa la caché por UID y, en
    último caso, el texto del mensaje. Si no hay forma, devuelve None.
    """
    uid, name = _extract_uid_name(entry)
    norm = normalize_uid(uid)
    if norm is None:
        log.warning("Mención sin UID válido; entrada cruda: %r", entry)
        return None
    person = make_person(norm, name, fallback_name=_name_from_text(content) if content else None)
    if person is None:
        log.warning("Mención con UID %s sin nombre visible; entrada cruda: %r", norm, entry)
    return person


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
        content = msg.get("content") if isinstance(msg.get("content"), str) else ""
        for entry in entries:
            person = _person_from_mention(entry, content if len(entries) == 1 else "")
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
