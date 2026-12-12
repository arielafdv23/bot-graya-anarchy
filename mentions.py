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

Los nombres visibles conservan emojis, otros alfabetos y símbolos decorativos;
solo se eliminan los caracteres de control. Un nombre nunca queda vacío: si el
nickname no tiene nada visible se usa un respaldo basado en el UID.
"""
from __future__ import annotations

import logging
import re
import unicodedata
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Optional

log = logging.getLogger("graya.mentions")

# Formato del nombre. Vacío = texto plano (lo más seguro para la API).
# Si quieres negrita y la app la soporta, usa "[B]" y "[/B]".
BOLD_OPEN = ""
BOLD_CLOSE = ""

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
        """Nombre visible (con el formato de BOLD_OPEN/BOLD_CLOSE). Nunca vacío."""
        name = clean_name(self.name) or fallback_name(self.uid)
        return f"{BOLD_OPEN}{name}{BOLD_CLOSE}"


@dataclass(frozen=True)
class Resolution:
    author: Optional[Person]
    recipient: Optional[Person]
    status: str
    source: Optional[str] = None  # "mention" | "reply" | None
    # Todos los destinatarios explícitos. recipient se conserva por compatibilidad
    # con comandos antiguos que esperan una sola Person.
    recipients: tuple[Person, ...] = ()


FetchMessage = Callable[[str, str], Awaitable[Optional[dict]]]


# --------------------------------------------------------------------------- #
# Utilidades de limpieza
# --------------------------------------------------------------------------- #
# Categorías que SIEMPRE se eliminan: control (Cc, incluye \x00 \r \x0b \x85...),
# sustitutos sueltos (Cs, rompen el JSON/UTF-8) y separadores de línea/párrafo.
_REMOVE_CATEGORIES = ("Cc", "Cs", "Zl", "Zp")

# Caracteres que no se ven. NO se eliminan, pero sirven para saber si un nombre
# tiene algo visible (si no, se usa el nombre de respaldo).
_NOT_VISIBLE = {
    0x00AD, 0x034F, 0x061C, 0x115F, 0x1160, 0x17B4, 0x17B5, 0x180E,
    0x200B, 0x200C, 0x200D, 0x200E, 0x200F, 0x2060, 0x2800, 0x3164,
    0xFEFF, 0xFFA0,
}


def strip_unprintable(text: Any, *, keep_newlines: bool = False) -> str:
    """
    Elimina SOLO caracteres de control (Cc, \\x00, \\r...), sustitutos sueltos y
    separadores de línea. Conserva emojis, otros alfabetos y símbolos.
    """
    if not isinstance(text, str):
        return ""
    out = []
    for ch in text:
        if ch == "\n":
            out.append("\n" if keep_newlines else " ")
            continue
        if ch in "\r\t":
            out.append(" ")
            continue
        if unicodedata.category(ch) in _REMOVE_CATEGORIES:
            continue
        out.append(ch)
    result = "".join(out)
    result = re.sub(r"[ ]{2,}", " ", result)
    if keep_newlines:
        result = re.sub(r" ?\n ?", "\n", result)
        result = re.sub(r"\n{3,}", "\n\n", result)
    return result.strip()


def _is_visible(text: str) -> bool:
    """True si el texto tiene al menos un carácter realmente visible."""
    for ch in text:
        if ch.isspace() or ord(ch) in _NOT_VISIBLE:
            continue
        if unicodedata.category(ch) in ("Cf", "Mn", "Mc", "Me"):
            continue
        return True
    return False


def strict_text(text: Any) -> str:
    """
    Versión conservadora de un texto (solo ASCII, letras latinas acentuadas y
    puntuación básica). Sirve para REINTENTAR un envío si la API rechaza el
    texto original; no se usa en el camino normal.
    """
    text = unicodedata.normalize("NFKC", strip_unprintable(text, keep_newlines=True))
    out = []
    for ch in text:
        if ch in "\n " or (ch.isascii() and ch.isprintable()):
            out.append(ch)
        elif "\u00a1" <= ch <= "\u00ff" and ch not in "\u00ad\u00d7\u00f7":
            out.append(ch)
        else:
            base = "".join(
                c for c in unicodedata.normalize("NFKD", ch)
                if not unicodedata.category(c).startswith("M")
            )
            if base and all(c.isascii() and c.isprintable() for c in base):
                out.append(base)
    result = re.sub(r"[ ]{2,}", " ", "".join(out))
    result = re.sub(r" ?\n ?", "\n", result)
    return result.strip()


def fallback_name(uid: Any) -> str:
    """Nombre de respaldo seguro, basado en los primeros caracteres del UID."""
    raw = re.sub(r"[^0-9a-zA-Z]", "", str(uid or ""))[:4]
    return f"Usuario {raw}" if raw else "Usuario"


def clean_name(name: Any) -> str:
    """
    Limpieza segura para nombres decorados: conserva emojis, kanjis, letras
    árabes y símbolos, pero elimina controles/formato invisibles y marcas
    combinadas que pueden causar invalid_content (incluido Zalgo).
    """
    raw = unicodedata.normalize("NFC", str(name or ""))
    out = []
    for ch in raw:
        category = unicodedata.category(ch)
        codepoint = ord(ch)

        # Caracteres de control/formato y sustitutos no válidos.
        if category in {"Cc", "Cf", "Cs", "Zl", "Zp"}:
            if ch in "\\r\\t\\n":
                out.append(" ")
            continue

        # Quitar marcas combinadas decorativas/apiladas, pero preservar
        # selectores emoji y el marcador de keycap para no romper emojis.
        if category in {"Mn", "Mc", "Me"} and not (
            codepoint == 0x20E3
            or 0xFE00 <= codepoint <= 0xFE0F
            or 0xE0100 <= codepoint <= 0xE01EF
        ):
            continue

        if ch in {"@", "<", ">"}:
            continue
        out.append(ch)

    name = re.sub(r"\\s+", " ", "".join(out)).strip()
    if BOLD_OPEN or BOLD_CLOSE:
        name = re.sub(r"[*\\[\\]]", "", name)
    if not _is_visible(name):
        return "Usuario"
    return name[:64].strip() or "Usuario"


def normalize_uid(uid: Any) -> Optional[str]:
    """Valida UID como texto opaco: admite UUID, números y cadenas alfanuméricas.

    Anarchy puede enviar identificadores con guiones (por ejemplo UUID) u otros
    formatos. No se intenta convertirlos a UUID ni alterar su representación;
    se conserva el valor exacto tras quitar espacios exteriores.
    """
    if isinstance(uid, bool):
        return None
    if isinstance(uid, int):
        uid = str(uid)
    if not isinstance(uid, str):
        return None

    value = uid.strip()
    if not value or len(value) > 160:
        return None
    # UID debe ser un token sin espacios ni caracteres de control. Permite
    # letras, números y separadores comunes usados en IDs (guion, guion bajo,
    # punto y dos puntos), incluyendo UUIDs como el enviado por Anarchy.
    if any(ch.isspace() or unicodedata.category(ch).startswith("C") for ch in value):
        return None
    if not re.fullmatch(r"[A-Za-z0-9._:-]+", value):
        return None
    if not any(ch.isalnum() for ch in value):
        return None
    return value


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


def make_person(uid: Any, name: Any, fallback_text: Any = None) -> Optional[Person]:
    """
    Construye una Person validando el UID (UID inválido -> None). El nombre
    sale, en este orden, de: 1) el del evento ya limpiado, 2) la caché por UID
    exacto, 3) `fallback_text` (no se cachea), 4) un nombre seguro basado en el
    UID. Así el nombre NUNCA queda vacío.
    """
    norm = normalize_uid(uid)
    if not norm:
        return None
    nm = clean_name(name)
    if nm:
        remember(norm, nm)
    else:
        nm = _NAME_CACHE.get(norm, "") or clean_name(fallback_text) or fallback_name(norm)
    return Person(uid=norm, name=nm)


def person_from_user(user: Any) -> Optional[Person]:
    """Para objetos de autores o de eventos `interaction` (`{uid, nickname}`)."""
    if not isinstance(user, dict):
        return None
    return _person_from_mention(user)


_UID_KEYS = ("uid", "userId", "user_id", "userID", "id")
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


def _names_from_text(content: Any) -> list[str]:
    """Extrae las etiquetas visibles @Nombre en orden, solo para mostrarlas."""
    if not isinstance(content, str):
        return []
    labels = re.findall(r"(?<!\\w)@([^\\s@]+)", content)
    names = []
    for label in labels:
        candidate = clean_name(label).strip(".,!?;:()[]{}<>")
        if candidate and candidate != "Usuario":
            names.append(candidate[:64])
    return names


def _name_from_text(content: Any, uid: Any = None) -> str:
    """Compatibilidad: devuelve la primera etiqueta @Nombre del mensaje."""
    names = _names_from_text(content)
    return names[0] if names else ""


def _person_from_mention(entry: Any, content: Any = "") -> Optional[Person]:
    """
    Interpreta una entrada de `message.mentions` o un autor (formato no
    documentado: se aceptan `{uid, nickname}`, `{user: {...}}`, otras claves
    comunes o un UID suelto). Con UID válido siempre devuelve una Person; si no
    hay nombre usable, usa la caché, el texto del mensaje o un respaldo por UID.
    """
    uid, name = _extract_uid_name(entry)
    log.warning(
        "DEBUG mention | entry=%r | uid=%r | name_raw=%r | name_clean=%r | "
        "cache=%r | content=%r | text_name=%r",
        entry, uid, name, clean_name(name),
        _NAME_CACHE.get(str(uid), ""), content,
        _name_from_text(content, uid) if content else "",
    )
    # Algunos payloads pueden entregar el UID numérico directamente; la
    # normalización lo convierte a string sin perder el soporte de dicts planos.
    norm = normalize_uid(uid)
    if norm is None:
        log.warning("Mención sin UID válido; entrada cruda: %r", entry)
        return None
    # Prioridad: nickname real del payload > caché > etiqueta @... > fallback UID.
    # clean_name() devuelve "Usuario" cuando no hay nombre, así que ese valor
    # genérico no debe bloquear la búsqueda en caché o en el texto.
    text_name = _name_from_text(content, norm) if content else ""
    cached_name = _NAME_CACHE.get(norm, "")
    payload_name = clean_name(name) if name else ""
    if payload_name == "Usuario":
        payload_name = ""

    display_name = payload_name or cached_name or text_name or fallback_name(norm)
    person = make_person(norm, display_name)

    if person is not None and not payload_name and not cached_name and text_name:
        # El UID estructurado mantiene la identidad; el texto solo da el rótulo.
        remember(norm, text_name)
    if person is not None and not payload_name and not cached_name and not text_name:
        log.warning("UID %s sin nickname ni nombre textual; se usa %r", norm, person.name)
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
    fetch_user: Optional[Callable[[str], Awaitable[Optional[dict]]]] = None,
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
        text_names = _names_from_text(content)
        for index, entry in enumerate(entries):
            # Para menciones múltiples, asociamos las etiquetas @ visibles por
            # orden con las entradas estructuradas de Anarchy. El UID sigue
            # viniendo exclusivamente de message.mentions, nunca del texto.
            label = text_names[index] if index < len(text_names) else ""
            person = _person_from_mention(entry, f"@{label}" if label else "")
            if person is None:
                invalid = True
            else:
                found[person.uid] = person
        if len(found) == 1 and not invalid:
            recipient = next(iter(found.values()))
            # Opcional: main.py puede pasar una función que consulte el perfil
            # en la API de Anarchy si la mención no trajo nombre y el cache/texto
            # tampoco lo resolvieron. Se evita asumir un endpoint aquí.
            if fetch_user and recipient.name.startswith("Usuario"):
                try:
                    profile = await fetch_user(recipient.uid)
                    if isinstance(profile, dict):
                        _, profile_name = _extract_uid_name(profile)
                        profile_name = clean_name(profile_name)
                        if profile_name and profile_name != "Usuario":
                            remember(recipient.uid, profile_name)
                            recipient = Person(uid=recipient.uid, name=profile_name)
                except Exception as exc:
                    log.debug("No se pudo consultar perfil UID %s: %s", recipient.uid, exc)
            return Resolution(author, recipient, OK, "mention", (recipient,))
        if found and not invalid:
            # Compatibilidad: recipient sigue apuntando al primero, mientras
            # recipients contiene a todos. Los comandos multiusuario deben
            # iterar recipients para generar una acción/texto por persona.
            all_recipients = tuple(found.values())
            return Resolution(author, all_recipients[0], OK, "mention", all_recipients)
        if found:
            return Resolution(author, None, AMBIGUOUS, "mention", tuple(found.values()))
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
            return Resolution(author, bot, OK, "reply", (bot,))
        return Resolution(author, None, INVALID, "reply")

    recipient = person_from_user(data.get("author"))
    if recipient is None:
        return Resolution(author, None, INVALID, "reply")
    return Resolution(author, recipient, OK, "reply")