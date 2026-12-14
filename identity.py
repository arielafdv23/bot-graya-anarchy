
"""Detección de llamadas directas a Graya / Lente."""
from __future__ import annotations

import re
import unicodedata


ALIASES = (
    "graya",
    "graia",
    "gray",
    "lente",
    "ojo de las grayas",
)

def normalize(text: str) -> str:
    text = unicodedata.normalize("NFKD", str(text or "").casefold())
    return "".join(c for c in text if not unicodedata.combining(c))


# Saludos o expresiones que suelen preceder una llamada directa.
_GREETING_RE = re.compile(
    r"^\s*(?:oye|ey|hey|hola|buenas|disculpa|perdona|"
    r"escucha|graya|lente)\s*[,!:;]?\s*",
    re.I,
)

# Verbos y expresiones que indican que se está hablando con el bot.
_DIRECT_RE = re.compile(
    r"\b(?:"
    r"puedes|podrias|quieres|ayuda|ayudame|ayudarme|"
    r"dime|explica|explicame|revisa|mira|escucha|"
    r"consulta|busca|recomiendame|cuentame|"
    r"haz|resuelve|ensename|"
    r"que|como|quien|cuando|donde|"
    r"opinas|crees|sabes|"
    r"estas|estás|"
    r"te\s+(?:amo|quiero|adoro)|"
    r"gracias|"
    r"me\s+ayudas"
    r")\b",
    re.I,
)

# Si el nombre está gobernado por estas expresiones,
# normalmente se trata de una referencia en tercera persona.
_OBJECT_RE = re.compile(
    r"\b(?:"
    r"habl[eé]\s+con|"
    r"vi|"
    r"conoc[ií]|"
    r"escuch[eé]|"
    r"encontr[eé]|"
    r"de|sobre|acerca\s+de|"
    r"opino\s+de|"
    r"pienso\s+en|"
    r"mencion[eé]"
    r")\s*$",
    re.I,
)

_NAME_RE = re.compile(
    r"(?<!\w)(@?ojo\s+de\s+las\s+grayas|@?graya|@?graia|@?gray|@?lente)(?!\w)",
    re.I,
)

def _is_direct(text: str, match: re.Match) -> bool:
    before = text[:match.start()]
    after = text[match.end():]

    before_trimmed = before.rstrip()
    after_trimmed = after.lstrip()

    # Una mención escrita con @ es una llamada explícita.
    if match.group(0).startswith("@"):
        return True

    # Nombre al inicio: "Graya, dime..." o "Lente ¿cómo estás?"
    if match.start() == 0:
        return True

    # Si el nombre es el objeto de una preposición o verbo de referencia,
    # no se interpreta como llamada.
    if _OBJECT_RE.search(before_trimmed):
        return False

    # Vocativo entre comas: "Tengo una duda, Graya, ..."
    if before_trimmed.endswith((",", ":", ";")):
        return True

    # Nombre al final: "¿Qué opinas, Graya?"
    if not after_trimmed.strip(" .!?¡¿"):
        return bool(
            _DIRECT_RE.search(before)
            or _GREETING_RE.match(before)
            or before_trimmed.endswith((",", ":", ";"))
        )

    # En mitad de la frase se exige una petición o pregunta clara.
    return bool(
        _DIRECT_RE.search(after)
        or _DIRECT_RE.search(before)
        or _GREETING_RE.match(before)
    )


def _remove_name(text: str, start: int, end: int) -> str:
    before = text[:start].rstrip()
    after = text[end:].lstrip()

    greeting = _GREETING_RE.match(before + " ")
    if greeting:
        before = before[greeting.end():].strip()

    if before.endswith((",", ":", ";")):
        before = before[:-1].rstrip()

    after = re.sub(r"^[,;:!]+\s*", "", after)

    result = f"{before} {after}".strip() if before and after else before or after
    result = re.sub(r"\s+([,;:!?])", r"\1", result)
    result = re.sub(r"\s{2,}", " ", result)

    if not re.search(r"\w", result):
        return ""

    return result.strip(" ,;:—")


def extract_call(message: str) -> str | None:
    """Devuelve el texto dirigido a Graya o None si no es una llamada."""
    text = str(message or "").strip()
    if not text:
        return None

    normalized = normalize(text)

    for match in _NAME_RE.finditer(normalized):
        if not _is_direct(normalized, match):
            continue

        # Normalized y original tienen longitud compatible en la mayoría
        # de los casos, pero usamos el match sobre el texto normalizado.
        # Como los alias son ASCII, sus offsets coinciden.
        return _remove_name(text, match.start(), match.end())

    return None
