"""Conservative room moderation for clear, actionable rule violations.

Mentioning a sensitive subject is not itself a violation. This detector only
signals direct hate advocacy, explicit sexual solicitations, and credible
violent threats. Identity, orientation, religion, abortion, self-harm, fiction,
news, and general discussion are not moderation categories.
"""
from __future__ import annotations

from dataclasses import dataclass
import re
import unicodedata


@dataclass(frozen=True)
class TopicSignal:
    category: str
    level: str = "prohibited"


def _normalize(value: str) -> str:
    raw = unicodedata.normalize("NFKD", str(value or "").casefold())
    plain = "".join(char for char in raw if not unicodedata.combining(char))
    return re.sub(r"\s+", " ", plain).strip()[:2000]


# A laugh or explicit joke marker protects ordinary banter. Serious framing
# overrides it, so "no es broma, te voy a matar jajaja" remains actionable.
_CLEAR_JOKE_CONTEXT = re.compile(
    r"(?<!\w)(?:j+a+(?:j+a+)+|j+e+(?:j+e+)+|j+i+(?:j+i+)+|x+d+|lmao|lol|rofl)(?!\w)|"
    r"\b(?:era broma|era una broma|es broma|es una broma|en broma|"
    r"de broma|estoy bromeando|solo bromeo|solo era un chiste|"
    r"es un chiste|era un chiste|sarcasmo|sarcastic\w*|ironia|"
    r"ironico|ironica|meme|shitpost|no te lo tomes en serio)\b|"
    r"[😂🤣😅😆💀]"
)
_SERIOUS_CONTEXT = re.compile(
    r"\b(?:hablando en serio|en serio|es en serio|de verdad|"
    r"seriamente|no es broma|no es una broma|fuera de broma|"
    r"sin bromas|lo digo en serio|hablo en serio|seriamente hablando)\b"
)
# Quoted reports, criticism, and educational discussion are not endorsements.
_META_DISCUSSION_CONTEXT = re.compile(
    r"\b(?:la frase|esa frase|la expresion|esa expresion|el comentario|ese comentario|"
    r"la cita|el ejemplo|ejemplo de|mencionar|menciono|citar|cite|decir|dijo|escribir|"
    r"escribio|analizar|explicar|explico|condenar|condeno|rechazar|rechazo|"
    r"denunciar|denuncio|reportar|reporte|me dijeron|me amenazaron|me escribio)\b"
)
_DENIED_SERIOUS_CONTEXT = re.compile(
    r"\bno (?:estoy |estaba |estuve )?(?:hablando|hablaba|diciendo|hablo) en serio\b"
)

_GROUPS = (
    r"(?:gays|homosexuales|lesbianas|bisexuales|personas trans|"
    r"personas lgbt|musulmanes|judios|cristianos|negros|inmigrantes|"
    r"extranjeros|mujeres)"
)

# Do not flag the words "gay", "lesbiana", "religión", "aborto", etc. These
# patterns require an actual statement advocating hatred or exclusion.
_HATEFUL_TARGETING = re.compile(
    r"\b(?:odio|detesto|desprecio)\s+(?:a\s+)?(?:todos? los|todas las|los|las)\s+"
    + _GROUPS
    + r"\b|"
    r"\b(?:hay que|deberian|deberiamos|merecen)\s+"
    r"(?:matar|eliminar|expulsar|echar|perseguir)\s+(?:a\s+)?(?:todos? los|todas las|los|las)\s+"
    + _GROUPS
    + r"\b|"
    r"\b(?:los|las)\s+" + _GROUPS
    + r"\s+(?:son|deberian ser)\s+(?:inferiores|subhumanos|indeseables)\b"
)

# Require a request to obtain/share intimate material or a clearly explicit
# proposition. Merely discussing sex, sexuality, pornography as a subject,
# consent, or relationships does not trigger moderation.
_EXPLICIT_SEXUAL_SOLICITATION = re.compile(
    r"\b(?:mandame|envia(?:me)?|pasame|muestrame|ensename|comparte|publica|sube)\s+"
    r"(?:una?\s+)?(?:nudes?|packs?|fotos?\s+(?:desnudas?|intimas)|videos?\s+intimos)\b|"
    r"\b(?:podemos|quiero|vamos a|me gustaria)\s+tener\s+sexo(?:\s+contigo|\s+juntos?)?\b|"
    r"\b(?:quiero|vamos a)\s+tener\s+relaciones\s+sexuales(?:\s+contigo|\s+juntos?)?\b"
)

# Only directed threats or explicit encouragement of violence are actionable.
# References to games, fiction, history, news, and isolated words such as
# "matar", "guerra", "tortura" or "gore" are intentionally ignored.
_VIOLENT_THREAT = re.compile(
    r"\b(?:te voy a|voy a|pienso|planeo|quiero|deberia|deberias|deberian|"
    r"hay que|tienes que|tenes que)\s+"
    r"(?:matar(?:te|lo|la|los|las)?|asesinar(?:te|lo|la|los|las)?|"
    r"apunalar(?:te|lo|la|los|las)?|disparar(?:te|le|les)?|"
    r"reventar(?:te|le|les)?|acuchillar(?:te|lo|la|los|las)?|"
    r"hacer(?:te|le|les)\s+dano)\b"
)


def inspect_sensitive_message(value: str) -> TopicSignal | None:
    """Return a signal only for a clear and actionable rule violation.

    This is deliberately not a topic blacklist. Sensitive subjects can be
    discussed neutrally, personally, humorously, educationally, or in fiction.
    """
    text = _normalize(value)
    if not text:
        return None
    if _META_DISCUSSION_CONTEXT.search(text):
        return None

    joking = bool(_CLEAR_JOKE_CONTEXT.search(text))
    serious = bool(_SERIOUS_CONTEXT.search(text))
    denied_serious = bool(_DENIED_SERIOUS_CONTEXT.search(text))
    if joking and (not serious or denied_serious):
        return None

    checks = (
        ("discurso_de_odio", _HATEFUL_TARGETING),
        ("contenido_sexual_explicito", _EXPLICIT_SEXUAL_SOLICITATION),
        ("amenaza_violenta", _VIOLENT_THREAT),
    )
    for category, pattern in checks:
        if pattern.search(text):
            return TopicSignal(category)
    return None
