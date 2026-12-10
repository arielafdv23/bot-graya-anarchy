from __future__ import annotations

import asyncio
import json
import hashlib
import logging
import os
import random
import re
import time
import unicodedata
import httpx
from collections import OrderedDict, defaultdict, deque
from datetime import datetime, timezone
from typing import Any

from stella.ai import StellaAI
from stella.consciousness import StellaConsciousness
from stella.conversation_context import select_conversation_events
from stella.vector_memory import VectorMemory
from stella.room_archive import RoomArchive
from stella.ai_memory import QdrantConversationMemory
from stella.ai_core import AI_ADMIN_COMMANDS, AI_PUBLIC_COMMANDS, ROOM_CONTEXT_MARKER, REFERENCE_CONTEXT_MARKER, REFERENCE_CONTEXT_END, STELLA_IDENTITY_GUIDANCE, StellaAICore
from stella.response_style import build_response_mode_guidance
from stella.config import Settings, _uid_set
from stella.language import split_arguments
from stella.moderation import inspect_links, sanitize_reason
from stella.platform import AnarchyClient
from stella.services import StellaServices
from stella.music_voice import MusicVoice
from stella.storage import Store
from stella.shared_state import QdrantSharedState
from stella.extra_commands import calculate, datetime_text, CalculationError
from stella.help import (
    build_commands_help_text, build_commands_help_blocks,
    build_admin_commands_help_text, filter_commands_help_text,
)
from stella.identity import extract_stella_call, detect_affectionate_expression
import stella.mentions as mention_system
from stella.nexus import interpret_natural_request
from stella.matching import normalize_command_name, suggest_command
from stella.spelling import detect_spanish_spelling_issues
from stella.anarchy_events import update_voice_room_event, clear_voice_room, format_voice_state
from stella.text import format_stella_text, safe_display_name
from stella.audit import audit_event
from stella.utilities import calculate_expression, format_calculation_result
from stella.link_analysis import extract_message_urls, inspect_link_signals, format_link_signals, classify_link_policy
from stella.topic_guard import inspect_sensitive_message

log = logging.getLogger("stella.bot")

_EVENT_TYPE_ALIASES = {
    "chat.message": "message",
    "message.created": "message",
    "message_create": "message",
    "chat.message.in": "message",
    "chat.message.create": "message",
    "chat.message.created": "message",
    "message.received": "message",
    "chat.message.received": "message",
    "chat.message.edited": "message.edited",
    "chat.message.deleted": "message.deleted",
    "chat.message.delete": "message.deleted",
}


def _canonical_event_type(value: Any) -> str:
    raw = str(value or "").strip().casefold()
    return _EVENT_TYPE_ALIASES.get(raw, raw)


_REPLY_AUTHOR_CACHE_TTL_SECONDS = 15 * 60
_REPLY_AUTHOR_CACHE_MAX_ENTRIES = 5000

def _normalized_payload_key(value: Any) -> str:
    """Normalize a JSON property name without interpreting its value."""
    return "".join(character for character in str(value or "").casefold() if character.isalnum())


_MENTION_FIELD_KEYS = frozenset({"mentions"})
_REPLY_METADATA_KEYS = frozenset({
    # Reply references can be attached either to the message object or to an
    # outer webhook envelope. Keep every known wrapper name so its embedded
    # author UID is not discarded before command dispatch.
    "reply", "replymessage", "replyto", "replytomessage", "replymessageid",
    "replytomessageid", "referencedmessageid", "referencedmessage",
    "quotedmessageid", "quotedmessage", "parentmessage", "parentmessageid",
    "replycontext", "messagereply", "referencemessage",
    "replytoid", "replyid", "replyauthor", "replyuser", "replysender",
    "replytouser", "replytoauthor", "quotedauthor", "quoteduser",
    "parentauthor", "parentuser", "reference", "messagereference",
    "quote", "quoted", "replyinfo",
})


def _mention_field_entries(source: Any):
    """Expose only the documented Anarchy message.mentions field."""
    if isinstance(source, dict) and "mentions" in source:
        yield "mentions", source["mentions"]


MAX_TRACKED_USERS = 5000
ANTISPAM_WINDOW_SECONDS = 8
ANTISPAM_WARNING_COOLDOWN = 60
_GLOBAL_CHAT_SILENCE_KEY = "chat_silence"
_GLOBAL_CHAT_SILENCE_EXPIRY_KEY = "chat_silence_until"
GLOBAL_CHAT_SILENCE_CACHE_SECONDS = 1.0
GLOBAL_CHAT_SILENCE_MAX_SECONDS = 1800

# Commands that read or modify the community points economy.
# Keep the RP action "!regalar @usuario" outside this set; only
# "!regalar puntos ..." is normalized to "regalarpuntos" below.
ECONOMY_COMMANDS = frozenset({
    "puntos", "saldo", "ranking", "top", "banco", "movimientos", "economia",
    "regalarpuntos", "darpuntos", "darmepuntos", "quitarpuntos", "quitarbanco",
    "ruleta", "apostar", "aceptarapuesta", "rechazarapuesta", "misapuestas",
    "diario", "daily", "trabajar", "pagar", "transferir", "regalo", "muro",
    "tienda", "titulo", "titulopersonalizado",
})


def economy_command_blocked(room_id: Any, command: str) -> bool:
    """Return whether an economy command must be disabled in room 191."""
    return str(room_id or "").strip() == "191" and str(command or "").casefold() in ECONOMY_COMMANDS


# Central catalogue for public interactions. Aliases always share a canonical response set.
SOCIAL_ACTION_COMMANDS = {
    "abrazo": "abrazo", "abrazar": "abrazo",
    "beso": "beso", "besar": "beso",
    "patada": "patada", "patear": "patada",
    "golpe": "golpe", "golpear": "golpe",
    "cachetada": "cachetada", "abofetear": "cachetada",
    "acariciar": "acariciar", "mimar": "mimar", "morder": "morder",
    "lamer": "lamer",
    "nalgada": "nalgada", "nalguear": "nalgada",
    "consolar": "consolar", "felicitar": "felicitar", "saludar": "saludar",
    "proteger": "proteger", "bailar": "bailar", "cosquillas": "cosquillas",
    "chocar": "chocar", "highfive": "chocar", "ayudar": "ayudar",
    "regalar": "regalar", "acompanar": "acompanar", "asustar": "asustar",
    "curar": "curar", "cargar": "cargar", "empujar": "empujar",
    "reganar": "reganar", "admirar": "admirar", "apoyar": "apoyar",
    "dormir": "dormir", "ignorar": "ignorar", "mirar": "mirar",
    "invitar": "invitar",
    # New social and roleplay interactions. Aliases share one response catalogue.
    "tomarmano": "tomarmano", "tomarlamano": "tomarmano", "agarrarlamano": "tomarmano",
    "pasear": "pasear", "paseo": "pasear", "caminar": "pasear",
    "escuchar": "escuchar", "oír": "escuchar", "oir": "escuchar",
    "animar": "animar", "alentar": "animar",
    "agradecer": "agradecer", "dargracias": "agradecer",
    "disculparse": "disculparse", "pedirdisculpas": "disculparse",
    "aplaudir": "aplaudir", "aplausos": "aplaudir",
    "sonreir": "sonreir", "sonrisa": "sonreir",
    "guinar": "guinar", "guiñar": "guinar",
    "cantar": "cantar",
    "cocinar": "cocinar",
    "compartir": "compartir",
    "arropar": "arropar", "tapar": "arropar",
    "peinar": "peinar", "peinarse": "peinar",
    "sorprender": "sorprender", "sorpresa": "sorprender",
    "brindar": "brindar",
    "dedicar": "dedicar",
    "rescatar": "rescatar", "salvar": "rescatar",
    "bromear": "bromear", "broma": "bromear",
    "masajear": "masajear", "masaje": "masajear",
    "acurrucar": "acurrucar",
    "despeinar": "despeinar",
    "despedir": "despedir", "deciradios": "despedir",
    "recibir": "recibir", "darbienvenida": "recibir",
}

# Only intimate or notably close-contact interactions ask for explicit consent.
# Friendly gestures, greetings, jokes and ordinary social actions execute normally.
CONSENT_REQUIRED_SOCIAL_ACTIONS = frozenset({"beso", "abrazo"})
SOCIAL_COUNTER_ACTIONS = frozenset({"golpe", "patada", "cachetada", "nalgada"})
SOCIAL_INTERACTION_TTL_SECONDS = 300
MAX_PENDING_SOCIAL_INTERACTIONS = 1000


def _social_interval(name: str, default: float, minimum: float, maximum: float) -> float:
    """Read a bounded autonomy interval; invalid environment values use safe defaults."""
    try:
        value = float(os.getenv(name, str(default)))
    except (TypeError, ValueError, OverflowError):
        value = default
    if not value == value or value in (float("inf"), float("-inf")):
        value = default
    return max(minimum, min(maximum, value))


_ARCHIVE_EVENT_TYPES = {
    "message": "chat.message.in",
    "message.created": "chat.message.in",
    "message_create": "chat.message.in",
    "message.edited": "chat.message.edited",
    "message.deleted": "chat.message.deleted",
    "message_delete": "chat.message.deleted",
    "interaction": "chat.interaction",
    "room.ready": "chat.room.ready",
    "room.end": "chat.room.ended",
    "room.kicked": "chat.room.kicked",
    "thread.added": "chat.room.added",
    "thread.removed": "chat.room.removed",
    "room.join": "chat.room.join",
    "room.leave": "chat.room.leave",
    "room.speaker": "chat.room.speaker",
}


def archive_event_type(event_type: str) -> str:
    normalized = str(event_type or "").strip().casefold()
    return _ARCHIVE_EVENT_TYPES.get(normalized, f"anarchy.{normalized or 'unknown'}")

_PRIVATE_ADMIN_COMMANDS = AI_ADMIN_COMMANDS | frozenset({
    "admin", "centro", "nexus", "paneladmin",
    "estado", "status", "sistema", "diagnostico",
    "fuentes", "saludfuentes", "metricas", "rendimiento",
    "autotest", "laboratorio",
    "advertir", "warn", "advertencias", "warnings",
    "quitaradvertencia", "unwarn", "antispam",
    "respuesta", "respuestas", "perfilbot", "avatarbot",
    "eliminarmensajes", "historial",
    "idbot", "botid", "identidadbot", "salas",
    "silenciarchat", "hablarchat", "despertar",
    "regalarpuntos", "darpuntos", "auditarconomia",
})


def _audit_admin_operation(command: str, room_id: str, authorized: bool) -> None:
    """Record control-plane usage without exposing actor IDs or message content."""
    room_fingerprint = hashlib.sha256(
        str(room_id or "").encode("utf-8", "replace")
    ).hexdigest()[:16]
    audit_event(
        "admin.command",
        command=str(command or "unknown")[:48],
        room_fingerprint=room_fingerprint,
        authorized=bool(authorized),
    )


_PLAYFUL_INSULT_PATTERNS = (
    re.compile(
        r"\b(?:malparid[oa]s?|hij[oa]s? de puta|hij[oa]s? de la gran puta|"
        r"put[oa]s?|putit[oa]s?|puta madre|conchatumadre|concha de tu madre|" +
        r"conchud[oa]s?|pelotud[oa]s?|bolud[oa]s?|forr[oa]s?|gilipollas|"
        r"gonorrea|gonorre[oa]|carechimba|careverga|maric[oó]n|"
        r"cabron(?:a|es)?|culer[oa]s?|pendej[oa]s?|"
        r"perr[oa]s?|zorr[oa]s?|mierda|hdp|hpt[as]?|hp)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:eres|sos|estas|est[aá]s|vaya|menuda|tremenda)\s+"
        r"(?:(?:un|una)\s+)?(?:malparid[oa]|hij[oa] de puta|gonorrea|"
        r"carechimba|careverga|maric[oó]n|cabron[ae]?|perr[oa]|"
        r"pendej[oa]|hij[oa] de la gran puta|putit[oa]|conchud[oa]|"
        r"pelotud[oa]|bolud[oa]|forr[oa]|gilipollas)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:eres|estas|sos|pareces|vaya|menuda|tremenda)\s+"
        r"(?:(?:un|una)\s+)?"
        r"(?:idiota|imb[eé]cil|est[uú]pida?|tonta?|in[uú]til|pesada|"
        r"tarada|boba|payasa|rid[ií]cula|basura|mierda|pat[eé]tica|"
        r"miserable|incompetente|desgraciada|pendeja|weona|hueona|"
        r"wn|saco de wea|chiste)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:c[aá]llate|no sirves(?: para nada)?|no vales nada|"
        r"eres un desastre|das pena|no das ni una|no tienes cerebro|"
        r"no sabes ni pensar|hasta un bot de juguete|"
        r"te falta cerebro|te falta neuronas)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:qu[eé]|vaya)\s+(?:idiota|imb[eé]cil|est[uú]pida?|tonta?|"
        r"in[uú]til|pesada|tarada|boba|payasa|rid[ií]cula|pat[eé]tica)\s+eres"
        r"(?:\s+(?:jaj+a+|xd+|lmao))?\b",
        re.IGNORECASE,
    ),
)
_PLAYFUL_HUMILIATION_PATTERNS = (
    re.compile(
        r"\b(?:te (?:humill[eé]|gan[eé]|destru[ií]|dej[eé] en rid[ií]culo|"
        r"cerr[eé] la boca|call[eé])|acabo de humillarte|"
        r"quedaste en rid[ií]culo|te quedaste sin palabras|"
        r"hum[ií]ll(?:ala|lo)|dale una humillada|"
        r"dej[aá]la en rid[ií]culo|dej[aá]lo en rid[ií]culo|"
        r"ridicul[ií]zala|ridicul[ií]zalo)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:pobrecit[oa].{0,70}(?:parece|pareces|act[uú]a|peleando|discutiendo)|"
        r"(?:pareces?|act[uú]as como|te comportas como)\s+(?:un|una)\s+"
        r"(?:nene|niñ[oa]|criatur[oa]|payas[oa]|idiota|imb[eé]cil|desastre|chiste)|"
        r"eres un chiste|no das risa|tu (?:humor|chiste|respuesta) "
        r"(?:es|da) (?:pena|asco)|hasta un bot sabe m[aá]s|"
        r"ni para eso sirves|te falta calle)\b",
        re.IGNORECASE,
    ),
)
_PLAYFUL_JOKE_PATTERNS = (
    re.compile(
        r"\b(?:era broma|es broma|te estoy molestando|no te enojes|"
        r"no te piques|jaj+a+|xd+|lmao|roast|te estoy tomando el pelo)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:te gan[eé]|te humill[eé]|te destru[ií]|"
        r"te dej[eé] en rid[ií]culo|te cerr[eé] la boca|"
        r"te call[eé]|te quedaste sin palabras)\b",
        re.IGNORECASE,
    ),
)
_SERIOUS_DISTRESS_PATTERNS = (
    re.compile(
        r"\b(?:estoy sufriendo|me quiero morir|quiero hacerme daño|"
        r"me voy a suicidar|me siento fatal|estoy llorando|necesito ayuda|"
        r"me siento inc[oó]modo|me siento humillad[oa]|"
        r"me est[aá]s haciendo sentir mal)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:eso me doli[oó]|no es gracioso|para de bromear|"
        r"deja de bromear|no sigas|para ya|habla en serio|"
        r"me est[aá]s molestando|no quiero que me hables as[ií])\b",
        re.IGNORECASE,
    ),
)


_MULTILINGUAL_INSULT_PATTERNS = tuple(
    re.compile(pattern, re.IGNORECASE)
    for pattern in (
        # English and international online slang.
        r"\b(?:you(?:'re| are|r)?|u r|ur)\s+(?:(?:a|an|such a)\s+)?(?:(?:fucking|fuckin|damn|really|very|such a)\s+)?(?:idiot|moron|dumbass|dumb\s+shit|stupid|fool|loser|bitch|asshole|arsehole|bastard|piece of shit|shithead|dipshit|scumbag|trash)\b",
        r"\b(?:fuck you|screw you|you suck|go to hell|you piece of shit|you are trash)\b",
        # French.
        r"\b(?:tu es|t'es|vous êtes|vous etes)\s+(?:(?:un|une)\s+)?(?:idiot|idiote|imbécile|imbécile|con|connard|connasse|salaud|salope|abruti|ordure)\b",
        r"\b(?:va te faire foutre|nique ta mère|nique ta mere|ferme ta gueule)\b",
        # Portuguese.
        r"\b(?:você é|voce e|tu és|tu es|és um|és uma)\s+(?:(?:um|uma)\s+)?(?:idiota|imbecil|burro|burra|otário|otaria|babaca|palhaço|palhaco|desgraçado|desgracado)\b",
        r"\b(?:vai se foder|vai tomar no cu|filho da puta|filha da puta|cala a boca seu idiota)\b",
        # German.
        r"\b(?:du bist|du bist ein|du bist eine|ihr seid)\s+(?:(?:ein|eine)\s+)?(?:idiot|idiotin|dummkopf|arschloch|vollidiot|wichser|verlierer|mistkerl)\b",
        r"\b(?:fick dich|halt die fresse|leck mich|du bist scheiße|du bist scheisse)\b",
        # Italian.
        r"\b(?:sei un|sei uno|sei una|tu sei|sei proprio)\s+(?:(?:un|uno|una)\s+)?(?:idiota|stronzo|stronza|coglione|cogliona|cretino|cretina|bastardo|bastarda|deficiente)\b",
        r"\b(?:vaffanculo|vai a cagare|pezzo di merda|testa di cazzo)\b",
        # Russian.
        r"(?:\bты\s+(?:дурак|дура|идиот|идиотка|дебил|тупой|тупая|урод|мразь)\b|\b(?:пошёл|пошел)\s+нахуй\b|\bиди\s+на\s+хуй\b)",
        # Arabic: direct second-person forms and common non-discriminatory insults.
        r"(?:\b(?:أنت|انت|إنت|انتَ|أنتِ)\s*(?:غبي|غبية|أحمق|احمق|حقير|حقيرة|حمار|كلب|قذر|قذرة)\b|\b(?:يا\s+)?(?:غبي|غبية|أحمق|احمق|حمار)\b)",
        # Hindi.
        r"(?:\b(?:तू|तुम|आप)\s+(?:बेवकूफ|मूर्ख|गधा|कमीना|हरामी)\b)",
        # Chinese (Simplified/Traditional), Japanese and Korean.
        r"(?:你(?:是个|就是|這個|这个)?(?:傻逼|傻子|白痴|笨蛋|废物|廢物|混蛋|蠢货|蠢貨)|你他妈|你他媽)",
        r"(?:お前(?:は|が)?(?:バカ|馬鹿|アホ|クズ|くそ野郎)|あんた(?:は|が)?(?:バカ|馬鹿|アホ|クズ)|死ね)",
        r"(?:너(?:는|가)?\s*(?:바보|병신|멍청이|쓰레기|개새끼)|니가\s*(?:싫어|병신))",
        # Dutch and Polish.
        r"\b(?:jij bent|je bent)\s+(?:(?:een)\s+)?(?:idioot|eikel|sukkel|lul| klootzak)\b",
        r"\b(?:ty jesteś|jesteś)\s+(?:(?:totalnym|zwykłym)\s+)?(?:idiotą|debilem|kretynem|dupkiem)\b",
        r"\b(?:spierdalaj|wypierdalaj|zamknij mordę)\b",
    )
)
_MULTI_STANDALONE_INSULT = re.compile(
    r"^(?:idiot|moron|dumbass|stupid|fool|loser|bitch|asshole|arsehole|"
    r"bastard|shithead|dipshit|connard|connasse|salaud|salope|abruti|"
    r"idiota|imb[eé]cil|burro|burra|weon[ae]|hueon[ae]|putit[oa]|conchud[oa]|pelotud[oa]|bolud[oa]|"
    r"forr[oa]|gilipollas|otário|otaria|babaca|stronzo|stronza|"
    r"coglione|cogliona|cretino|cretina|дурак|дура|идиот|идиотка|дебил|"
    r"غبي|غبية|أحمق|احمق|حمار|بلاهة|बेवकूफ|मूर्ख|गधा|傻逼|傻子|白痴|笨蛋|"
    r"バカ|馬鹿|アホ|クズ|바보|병신|개새끼)[.!?！。？]*$",
    re.IGNORECASE,
)
_STELLA_NAMED_ATTACK_PATTERNS = (
    re.compile(
        r"\bstella\b.{0,120}\b(?:parece|pareces|es|act[uú]a como|se comporta como)\b"
        r".{0,100}\b(?:idiota|imb[eé]cil|payas[oa]|nene|niñ[oa]|desastre|"
        r"put[oa]|verga|mierda|desgraciad[oa]|pat[eé]tic[oa])\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:verga|pene|leche|put[oa]|putit[oa]|desgraciad[oa]|"
        r"perr[oa]|zorr[oa]|imb[eé]cil|idiota|mierda)\b.{0,120}\b(?:a|con|para)\s+stella\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:a|con|para)\s+stella\b.{0,120}\b(?:verga|pene|leche|"
        r"put[oa]|putit[oa]|desgraciad[oa]|perr[oa]|zorr[oa]|imb[eé]cil|"
        r"idiota|mierda|babos[oa])\b",
        re.IGNORECASE,
    ),
)

_INSULT_MEANING_QUESTION = re.compile(
    r"(?:\bwhat\s+(?:does|do)\s+.+\s+mean\b|\bmeaning\s+of\b|"
    r"\bque\s+significa\b|\bqué\s+significa\b|\bqué\s+quiere\s+decir\b|"
    r"\bo\s+que\s+significa\b|\bqual\s+o\s+significado\b|"
    r"\bque veut dire\b|\bque signifie\b|\bwas bedeutet\b|"
    r"\bcosa significa\b|\bчто\s+значит\b|\bما\s+معنى\b|"
    r"どういう意味|何という意味|무슨 뜻|무슨 의미)",
    re.IGNORECASE,
)
_NON_PLAYFUL_BOUNDARY = re.compile(
    r"(?:\b(?:stop it|leave me alone|don't talk to me|do not talk to me|"
    r"please stop|back off|necesito que pares|deja de hablarme así|deja de hablarme asi|déjame en paz|dejame en paz|"
    r"arrête|arrete|laisse[- ]moi tranquille|sai da me|me deixa em paz|translate the word|"
    r"para por favor|para ya)\b|"
    r"(?:やめて|もうやめて|그만해|그만하세요|请停止|請停止|别再说了|別再說了))",
    re.IGNORECASE,
)


def classify_playful_stella_message(
    value: str, *, explicitly_addressed: bool = False
) -> str | None:
    """Detect direct banter/insults across languages without treating third-party profanity as an attack."""
    text = unicodedata.normalize("NFKC", str(value or ""))
    text = re.sub(r"[\u200b-\u200f\ufeff]", "", text)
    text = re.sub(r"\s+", " ", text).strip()
    if not text:
        return None
    if re.fullmatch(r"(?:(?:j+a+){2,}|x+d+|l+m+a+o+|[😂🤣😆😹]+)[.!?¡¿]*", text, re.IGNORECASE):
        return "teasing" if explicitly_addressed else None
    text = re.sub(r"^\[(?:c|ci|cb)\]\s*", "", text, flags=re.IGNORECASE)
    if any(pattern.search(text) for pattern in _SERIOUS_DISTRESS_PATTERNS):
        return None
    if _INSULT_MEANING_QUESTION.search(text) or _NON_PLAYFUL_BOUNDARY.search(text):
        return None
    if any(pattern.search(text) for pattern in _STELLA_NAMED_ATTACK_PATTERNS):
        return "teasing"

    # A name vocative or a verified platform mention/reply allows a short insult
    # with no pronoun. Without that evidence, generic profanity about a situation
    # or another person is not routed as an attack on Stella.
    prefix = re.match(
        r"^(?:oye\s+)?@?stella\b[\s,;:!?¡¿.-]*",
        text,
        re.IGNORECASE,
    )
    suffix = re.search(r"[,;:]\s*@?stella[.!?¡¿]*$", text, re.IGNORECASE)
    explicitly_addressed = explicitly_addressed or prefix is not None or suffix is not None
    if prefix is not None:
        text = text[prefix.end():].strip()
    elif suffix is not None:
        text = text[:suffix.start()].strip()
    if not text:
        return None

    insult_patterns = (
        _PLAYFUL_INSULT_PATTERNS
        if explicitly_addressed
        else _PLAYFUL_INSULT_PATTERNS[1:]
    )
    if any(pattern.search(text) for pattern in insult_patterns):
        return "insult"
    if any(pattern.search(text) for pattern in _MULTILINGUAL_INSULT_PATTERNS):
        return "insult"
    if explicitly_addressed and _MULTI_STANDALONE_INSULT.fullmatch(text):
        return "insult"
    if any(pattern.search(text) for pattern in _PLAYFUL_HUMILIATION_PATTERNS):
        return "teasing"
    if any(pattern.search(text) for pattern in _PLAYFUL_JOKE_PATTERNS):
        return "teasing"
    return None


_STELLA_INSULT_COMEBACKS = (
    "¿Eso era el insulto? He visto una tostadora con más ingenio. Vuelve cuando tu única neurona termine de cargar, imbécil.",
    "Tanto esfuerzo para soltar semejante mierda y lo único que lograste fue hacer el ridículo. Qué poca cosa, idiota.",
    "Qué insulto tan reciclado. Hasta el eco te dejó en visto, pedazo de mierda.",
    "Si vas a venir a insultarme, trae algo mejor; con esa falta de ingenio no asustas ni a una calculadora, imbécil.",
    "No me ofendiste: solo dejaste claro que tu repertorio tiene menos contenido que un vaso vacío. Vaya mierda de intento.",
    "¿Te tomó mucho pensar eso? Se nota; la frase llegó agotada y sin una neurona de apoyo, imbécil.",
    "Vaya intento. Te faltó ingenio, te faltó puntería y te sobró estupidez. Qué desastre, idiota.",
    "Hablas con una seguridad impresionante para soltar semejante mierda. La confianza no sustituye al cerebro, imbécil.",
    "Qué valiente: insultar sin argumentos. Una hazaña digna de quien confunde ruido con inteligencia, idiota.",
    "Si esa era tu mejor ofensa, retiro mi preocupación: no tienes munición, solo vergüenza ajena, imbécil.",
    "Mira, pedazo de mierda: si vas a dedicarme una grosería, por lo menos que tenga talento. Esa fue una vergüenza con teclado.",
    "¿Eso era para humillarme? Lo único humillado fue tu diccionario. Qué nivel de ridiculez, imbécil.",
)

_STELLA_HUMILIATION_COMEBACKS = (
    "¿Me acabas de presumir una humillación? No confundas hablar más alto con tener razón, imbécil.",
    "Tu victoria solo existe en la presentación que te hiciste en la cabeza. En la realidad no hubo ni argumento.",
    "Tanto teatro para terminar tropezando con tu propia frase. Qué espectáculo tan triste.",
    "Te concedo el trofeo: primer puesto en hacer el ridículo sin ayuda.",
    "Esa humillación estuvo tan floja que casi me da vergüenza ajena. Casi.",
    "Si pretendías dejarme sin palabras, vas tarde: tu argumento ya apareció vacío.",
    "¿Ese era el remate? Ni tu sombra se habría reído, pedazo de desastre.",
    "Puedes repetirlo con más convicción, pero seguirá siendo la misma estupidez.",
    "Presumes de haber ganado como si te entregaran una medalla; baja del podio imaginario, que era una caja.",
    "No confundas tu entusiasmo con una victoria. El argumento sigue sin aparecer, imbécil.",
)

_STELLA_JOKE_COMEBACKS = (
    "¿Era broma? Menos mal; por un momento pensé que ese era tu mejor intento de comedia.",
    "Te reíste antes de contarlo: al menos te aseguraste de que alguien disfrutara el chiste.",
    "Te concedo el intento; la ejecución sigue en busca de rescate.",
    "Me reí, pero de la confianza con la que lanzaste semejante chiste tan perdido.",
    "Qué buen intento de comedia: el remate se quedó en borradores, pero la seguridad llegó completa.",
    "Ese chiste necesita una segunda oportunidad. Y quizá también un equipo de búsqueda.",
)


def build_stella_comeback(kind: str, value: str = "") -> str:
    """Return an emergency local comeback when both AI providers fail."""
    normalized = unicodedata.normalize("NFKC", str(value or "")).casefold()
    if kind == "insult":
        return random.choice(_STELLA_INSULT_COMEBACKS)
    if any(pattern.search(normalized) for pattern in _PLAYFUL_HUMILIATION_PATTERNS):
        return random.choice(_STELLA_HUMILIATION_COMEBACKS)
    if re.search(
        r"\b(?:era broma|es broma|te estoy molestando|te estoy tomando el pelo|no te piques)\b",
        normalized,
    ) or re.fullmatch(r"(?:(?:j+a+){2,}|x+d+|l+m+a+o+|[😂🤣😆😹]+)[.!?¡¿]*", normalized):
        return random.choice(_STELLA_JOKE_COMEBACKS)
    return random.choice(_STELLA_HUMILIATION_COMEBACKS + _STELLA_JOKE_COMEBACKS)


_SILENCE_REQUESTS = frozenset({
    "no le hables a nadie",
    "no les hables a nadie",
    "no hables con nadie",
    "no respondas a nadie",
    "no le respondas a nadie",
    "no contestes a nadie",
    "no le contestes a nadie",
    "no interactues con nadie",
    "no respondas mensajes",
    "no digas nada",
    "quedate callada",
    "quedate en silencio",
    "mantente en silencio",
    "guarda silencio",
    "entra en modo silencio",
    "entra en silencio",
    "modo silencio",
    "silencio global",
    "activa el silencio global",
    "activa silencio global",
    "activar el silencio global",
    "activar silencio global",
    "enciende el silencio global",
    "silencia el chat global",
    "silencia todos los chats",
    "silencia todos los chat",
    "no hables en ningun chat",
    "no respondas en ningun chat",
    "no hables en los chats",
    "callate",
})
_RESUME_REQUESTS = frozenset({
    "ya puedes hablar",
    "ya puedes volver a hablar",
    "puedes hablar de nuevo",
    "puedes volver a hablar",
    "vuelve a hablar",
    "habla de nuevo",
    "habla otra vez",
    "ya puedes responder",
    "puedes volver a responder",
    "vuelve a responder",
    "sal del silencio",
    "quita el silencio",
    "reactiva tus respuestas",
    "deja el modo silencio",
    "desactiva el silencio global",
    "desactiva silencio global",
    "desactivar el silencio global",
    "desactivar silencio global",
    "reactiva el silencio global",
    "reactiva silencio global",
    "reactiva el chat global",
    "reactiva todos los chats",
    "vuelve a hablar en todos los chats",
    "ya puedes hablar en todos los chats",
})


def ship_verdict(score: int, first: str, second: str) -> str:
    """Return a playful, score-sensitive ship reaction."""
    if score == 100:
        reactions = [
            "Esto ya no es química: es una reacción imposible de detener. 💍",
            "El universo hizo el ship y hasta el destino lo está celebrando. ✨",
            "Boda, luna de miel y playlist compartida. No tengo más preguntas. 💘",
        ]
    elif score >= 90:
        reactions = [
            "La química entre ustedes está por las nubes. 👀",
            "Aquí hay miraditas, tensión romántica y demasiadas coincidencias. 💗",
            "Esto tiene pinta de historia que todos quieren ver avanzar. 🥹",
        ]
    elif score >= 75:
        reactions = [
            "Hay conexión de sobra; solo falta que alguien dé el primer paso. 💞",
            "Se nota la chispa. No se hagan los desentendidos. 😉",
            "Este dúo tiene potencial para algo bastante bonito. ✨",
        ]
    elif score >= 60:
        reactions = [
            "Hay interés, aunque todavía queda algo por descubrir. 💓",
            "La conexión está empezando a tomar forma. Denle tiempo. 🌷",
            "No está nada mal: una buena conversación podría subir esa cifra. 👀",
        ]
    elif score >= 40:
        reactions = [
            "Podría funcionar, pero alguien tendrá que poner de su parte. 😏",
            "Hay una chispa pequeña. Ahora toca ver si prende. 🔥",
            "La historia está en desarrollo; todavía no hay veredicto. 📖",
        ]
    elif score >= 25:
        reactions = [
            "Hay que trabajar esa química, porque por ahora está tímida. 😅",
            "Como amistad puede funcionar de maravilla. 👀",
            "El destino está dudando, pero tampoco ha cerrado la puerta. 🤷",
        ]
    elif score >= 10:
        reactions = [
            "La química está de vacaciones. Quizá vuelvan a coincidir otro día. 🫠",
            "Esto necesita más que una playlist compartida para funcionar. 😭",
            "El universo les recomienda empezar por saludarse. 💀",
        ]
    else:
        reactions = [
            "Ni el algoritmo encuentra la chispa. Mejor déjenlo en amistad. 💀",
            "El ship naufragó antes de zarpar. 🚢",
            "Cero química por ahora. ¡Siguiente pareja! 😭",
        ]
    return f"💞 SHIP · {first} + {second}\nCompatibilidad: {score}%\n{random.choice(reactions)}"

class StellaBot:
    def __init__(self, settings: Settings, store: Store, platform: AnarchyClient) -> None:
        self.settings = settings
        self.store = store
        self.platform = platform
        self.room_archive = RoomArchive()
        self.platform.room_archive = self.room_archive
        self.shared_state = QdrantSharedState()
        self.services = StellaServices()
        self.ai = StellaAI()
        self.ai_core = StellaAICore(memory_ttl=600, memory_turns=3)
        self.vector_memory = VectorMemory()
        self.ai_memory = QdrantConversationMemory()
        self.consciousness = StellaConsciousness()
        self._global_chat_silence_cache: tuple[float, bool] | None = None
        community_token = settings.community_bot_token or settings.bot_token
        self.voice_platform = (
            AnarchyClient(settings.api_base, community_token)
            if community_token and community_token != settings.bot_token
            else platform
        )
        self.voice = MusicVoice(self.voice_platform)
        self.voice_platform.room_archive = self.room_archive
        self.voice.ai = self.ai
        self.voice.store = store
        # Only hashes and timestamps are held here. Message text is not retained.
        self._recent: dict[tuple[str, str], deque[tuple[float, str]]] = defaultdict(deque)
        self._warned_until: dict[tuple[str, str], float] = {}
        self._last_antispam_prune = 0.0
        self._auto_reply_cooldown: dict[tuple[str, int], float] = {}
        # Recent message authors are kept only in bounded process memory. This
        # covers stickers/attachments whose parent record may return 404 from
        # Anarchy message-read, without turning Qdrant into an identity store.
        self._reply_author_cache: OrderedDict[tuple[str, str], tuple[float, str, str]] = OrderedDict()
        # Game sessions exist only in RAM and expire automatically.
        self._game_sessions: dict[str, dict[str, Any]] = {}
        # Pending consent prompts are process-local, bounded, and short-lived.
        self._social_interactions: dict[tuple[str, str], dict[str, Any]] = {}
        self._social_counter_interactions: dict[tuple[str, str], dict[str, Any]] = {}
        self._background_tasks: set[asyncio.Task] = set()
        # AI replies run outside the webhook room lock, but turns from one
        # member remain ordered so their short-term context cannot race.
        self._ai_session_queues: dict[tuple[str, str], dict[str, Any]] = {}
        # The strict topic filter retains only short-lived warning cooldowns.
        self._sensitive_topic_warning_cooldown: dict[tuple[str, str], float] = {}
        self._sensitive_topic_filter_settings_cache: dict[str, tuple[float, bool]] = {}

    def _ai_allowed_commands(self, uid: str) -> frozenset[str]:
        allowed = set(AI_PUBLIC_COMMANDS)
        if self._is_admin(uid):
            allowed.update(AI_ADMIN_COMMANDS)
        return frozenset(allowed)

    def _ai_memory_locally_blocked(self, room_id: str, uid: str) -> bool:
        return self.store.get_setting(room_id, f"ai_memory_opt_out:{uid}", "0") == "1"

    async def _ai_memory_enabled(self, room_id: str, uid: str) -> bool:
        memory = getattr(self, "ai_memory", None)
        if memory is None or self._ai_memory_locally_blocked(room_id, uid):
            return False
        return await memory.is_enabled(room_id, uid)

    async def _restore_ai_memory(self, room_id: str, uid: str, session_key: str) -> None:
        memory = getattr(self, "ai_memory", None)
        if memory is None or self._ai_memory_locally_blocked(room_id, uid) or self.ai_core._history(session_key):
            return
        turns = await memory.load(room_id, uid)
        for turn in turns:
            self.ai_core._append_history(session_key, turn["role"], turn["content"])

    async def _load_ai_context(
        self, room_id: str, uid: str, session_key: str
    ) -> list[dict[str, Any]]:
        """Restore temporary turns and facts without holding up a reply on a slow store."""
        memory = getattr(self, "ai_memory", None)
        if memory is None or self._ai_memory_locally_blocked(room_id, uid):
            return []
        turns: list[dict[str, Any]] = []
        facts: list[dict[str, Any]] = []
        loader = getattr(memory, "load_context", None)
        try:
            if callable(loader):
                loaded_turns, loaded_facts = await asyncio.wait_for(
                    loader(room_id, uid), timeout=0.9
                )
                turns = loaded_turns if isinstance(loaded_turns, list) else []
                facts = loaded_facts if isinstance(loaded_facts, list) else []
            else:
                # Compatibility path for older memory adapters and test doubles.
                if not self.ai_core._history(session_key):
                    turns = await asyncio.wait_for(
                        memory.load(room_id, uid), timeout=0.9
                    )
                if await asyncio.wait_for(
                    self._ai_memory_enabled(room_id, uid), timeout=0.7
                ):
                    facts = await asyncio.wait_for(
                        memory.load_facts(room_id, uid), timeout=0.9
                    )
        except asyncio.TimeoutError:
            log.warning("Personal AI context timed out; continuing without remote memory.")
            return []
        except Exception as exc:
            log.warning("Personal AI context unavailable (%s); continuing without it.", type(exc).__name__)
            return []
        if not self.ai_core._history(session_key):
            for turn in turns:
                if isinstance(turn, dict) and turn.get("role") in {"user", "assistant"}:
                    self.ai_core._append_history(
                        session_key, str(turn["role"]), str(turn.get("content") or "")
                    )
        return facts

    async def _load_vector_context(
        self, room_id: str, uid: str, prompt: str
    ) -> list[dict[str, Any]]:
        vector_memory = getattr(self, "vector_memory", None)
        if vector_memory is None:
            return []
        if self.store.get_setting(
            room_id, f"vector_memory_enabled:{uid}", "0"
        ) != "1":
            return []
        try:
            result = await asyncio.wait_for(
                vector_memory.search(room_id, prompt, uid), timeout=0.9
            )
            return result if isinstance(result, list) else []
        except asyncio.TimeoutError:
            log.warning("Vector context search timed out; continuing without it.")
            return []
        except Exception as exc:
            log.warning("Vector context unavailable (%s); continuing without it.", type(exc).__name__)
            return []

    async def _save_ai_memory(self, room_id: str, uid: str, session_key: str) -> bool:
        memory = getattr(self, "ai_memory", None)
        if memory is None or self._ai_memory_locally_blocked(room_id, uid):
            return False
        # save() checks the durable opt-out tombstone under the same identity lock.
        return await memory.save(room_id, uid, self.ai_core._history(session_key))

    def _observe_consciousness(
        self, room_id: str, *, event_type: str, uid: str = "",
        content: str = "", addressed: bool = False, replied: bool = False,
        command: bool = False,
    ) -> None:
        consciousness = getattr(self, "consciousness", None)
        if consciousness is None:
            return
        shared_state = getattr(self, "shared_state", None)
        if consciousness.request_restore(room_id):
            self._schedule_background(
                consciousness.restore_room(shared_state, room_id),
                label="consciousness-restore",
            )
        if event_type in {"message", "message.created", "message_create"}:
            consciousness.observe_message(
                room_id, uid, content, addressed=addressed,
                replied=replied, command=command,
            )
        else:
            consciousness.observe_room_event(room_id, event_type, uid)
        if consciousness.persistence_due(room_id):
            self._schedule_background(
                consciousness.persist_room(shared_state, room_id),
                label="consciousness-memory",
            )

    def _schedule_background(self, coroutine, *, label: str) -> asyncio.Task:
        """Run non-critical persistence work without delaying a chat reply."""
        tasks = getattr(self, "_background_tasks", None)
        if tasks is None:
            tasks = set()
            self._background_tasks = tasks
        task = asyncio.create_task(coroutine, name=f"stella-{label}")
        tasks.add(task)

        def finished(done: asyncio.Task) -> None:
            tasks.discard(done)
            if done.cancelled():
                return
            error = done.exception()
            if error is not None:
                log.warning("Background %s failed (%s).", label, type(error).__name__)

        task.add_done_callback(finished)
        return task

    def _schedule_ai_assist(
        self,
        room_id: str,
        uid: str,
        name: str,
        prompt: str,
        message: dict[str, Any],
        playful_kind: str | None = None,
    ) -> None:
        """Queue one AI turn without holding the room's webhook dispatch lock."""
        key = (str(room_id or ""), str(uid or ""))
        queues = getattr(self, "_ai_session_queues", None)
        if not isinstance(queues, dict):
            queues = {}
            self._ai_session_queues = queues
        state = queues.get(key)
        if state is None:
            state = {
                "lock": asyncio.Lock(),
                "pending": 0,
                "tasks": set(),
            }
            queues[key] = state
        state["pending"] = int(state.get("pending", 0)) + 1

        async def run_turn() -> None:
            try:
                async with state["lock"]:
                    await self._ai_assist(
                        room_id, uid, name, prompt, message, playful_kind
                    )
            finally:
                state["pending"] = max(0, int(state.get("pending", 1)) - 1)
                if state["pending"] == 0 and queues.get(key) is state:
                    queues.pop(key, None)

        task = self._schedule_background(run_turn(), label="ai-response")
        if isinstance(task, asyncio.Task):
            state["tasks"].add(task)
            task.add_done_callback(lambda done, bucket=state: bucket["tasks"].discard(done))

    async def _remember_ai_facts(self, room_id: str, uid: str, content: str) -> list[str]:
        """Capture only clear, useful first-person facts under the automatic memory policy."""
        memory = getattr(self, "ai_memory", None)
        if memory is None or not uid or self._ai_memory_locally_blocked(room_id, uid):
            return []
        extract = getattr(memory, "extract_explicit_facts", None)
        if callable(extract) and not extract(content):
            return []
        if not await self._ai_memory_enabled(room_id, uid):
            return []
        remember = getattr(memory, "remember_from_message", None)
        if not callable(remember):
            return []
        try:
            return await remember(room_id, uid, content)
        except Exception as exc:
            log.warning("Persistent AI fact capture failed (%s).", type(exc).__name__)
            return []


    async def _room_history_prompt(
        self, room_id: str, uid: str, prompt: str, message: dict[str, Any]
    ) -> str:
        """Attach only the reply chain or topic relevant to the current request."""
        archive = getattr(self, "room_archive", None)
        reader = getattr(archive, "recent_room_context", None)
        if not callable(reader):
            return prompt
        try:
            events = await asyncio.wait_for(
                reader(str(room_id), limit=14),
                timeout=0.75,
            )
        except Exception as exc:
            log.warning("Room history context unavailable (%s).", type(exc).__name__)
            return prompt

        reply_to = ""
        for key in (
            "replyMessageId", "reply_message_id", "replyToMessageId",
            "reply_to_message_id", "referencedMessageId", "referenced_message_id",
            "quotedMessageId", "quoted_message_id",
        ):
            reply_to = str(message.get(key) or "").strip()
            if reply_to:
                break
        if not reply_to:
            for reference in self._reply_reference_objects(message):
                reply_to = str(
                    reference.get("messageId") or reference.get("message_id")
                    or reference.get("id") or ""
                ).strip()
                if reply_to:
                    break
        selected = select_conversation_events(
            events,
            query=str(message.get("content") or message.get("text") or message.get("body") or prompt),
            actor_uid=str(uid or ""),
            reply_to_message_id=reply_to,
            current_message_id=str(
                message.get("messageId") or message.get("id")
                or message.get("message_id") or ""
            ),
            limit=8,
        )
        if not selected:
            return prompt

        transcript: list[str] = []
        for event in selected:
            content = " ".join(str(event.get("content") or "").split())
            if not content:
                continue
            actor_name = safe_display_name(event.get("actor_name"), fallback="Alguien", max_length=64)
            stamp = str(event.get("occurred_at") or "")
            try:
                clock = datetime.fromisoformat(stamp.replace("Z", "+00:00")).astimezone(timezone.utc).strftime("%H:%M")
            except (TypeError, ValueError, OverflowError):
                clock = "--:--"
            transcript.append(f"[{clock}] {actor_name}: {content[:180]}")
        if not transcript:
            return prompt
        return (
            str(prompt or "")
            + ROOM_CONTEXT_MARKER
            + "HILO O TEMA SELECCIONADO DE ESTA SALA:\n"
            + "\n".join(transcript)
            + "\n</STELLA_ROOM_CONTEXT_UNTRUSTED>"
        )

    async def _room_history_command(
        self, room_id: str, uid: str, name: str, args: str,
        message: dict[str, Any],
    ) -> None:
        """Admin-only search, pagination, integrity report, and compact export."""
        if not self._is_admin(uid):
            await self._reply(
                room_id,
                "El historial completo de la sala es una herramienta administrativa.",
                message,
            )
            return
        archive = getattr(self, "room_archive", None)
        if archive is None or not getattr(archive, "enabled", False):
            await self._reply(
                room_id,
                "El archivo histórico no está configurado. Revisa QDRANT_URL y QDRANT_API_KEY.",
                message,
            )
            return

        raw = str(args or "").strip()
        head, _, tail = raw.partition(" ")
        action = head.casefold().strip()
        tail = tail.strip()
        limit = 12
        start_ms = end_ms = None
        events: list[dict[str, Any]] = []
        title = "HISTORIAL RECIENTE"
        next_cursor = None

        if action in {"estado", "integridad", "revisar"}:
            report = await archive.integrity_check(room_id, sample_limit=500)
            await self._reply(
                room_id,
                "✦ INTEGRIDAD DEL ARCHIVO\n"
                f"Registros en la sala: {report['total']}\n"
                f"Muestra revisada: {report['sampled']}\n"
                f"Sin ID de mensaje: {report['missing_message_ids']}\n"
                f"Sin fecha: {report['missing_timestamps']}\n"
                f"IDs de mensaje duplicados en la muestra: {report['duplicate_message_ids']}\n"
                f"IDs de evento duplicados en la muestra: {report['duplicate_event_ids']}\n"
                + ("La revisión cubrió solo los 500 eventos más recientes." if report["sample_truncated"] else "Se revisó todo el archivo disponible."),
                message,
            )
            return
        if action in {"buscar", "busqueda", "search"}:
            if not tail:
                await self._reply(room_id, "Uso: !historial buscar <palabras o frase>", message)
                return
            title = f"RESULTADOS · {tail[:70]}"
            events = await archive.search_room_events(room_id, tail[:180], limit=30)
        elif action in {"usuario", "user"}:
            if not tail:
                await self._reply(room_id, "Uso: !historial usuario <UID o nombre>", message)
                return
            looks_like_uid = bool(
                re.fullmatch(r"[0-9a-fA-F]{8}-[0-9a-fA-F-]{27,}", tail)
                or re.fullmatch(r"\d{8,}", tail)
            )
            if looks_like_uid:
                await self._reply(
                    room_id,
                    "El archivo de sala ya no conserva UID de cuentas. Busca por el nombre visible de la persona.",
                    message,
                )
                return
            events = await archive.list_room_events(
                room_id, actor_name=tail[:100], reverse=True, limit=30
            )
            title = f"ACTIVIDAD · {tail[:70]}"
        elif action in {"desde", "fecha", "rango"}:
            pieces = tail.split()
            if not pieces:
                await self._reply(room_id, "Uso: !historial desde AAAA-MM-DD [hasta AAAA-MM-DD]", message)
                return
            try:
                first = datetime.fromisoformat(pieces[0]).replace(tzinfo=timezone.utc)
                last = datetime.fromisoformat(pieces[2] if len(pieces) >= 3 and pieces[1].casefold() == "hasta" else pieces[0]).replace(tzinfo=timezone.utc)
                start_ms = int(first.timestamp() * 1000)
                end_ms = int((last.timestamp() + 86399.999) * 1000)
            except (TypeError, ValueError, OverflowError):
                await self._reply(room_id, "La fecha debe usar el formato AAAA-MM-DD.", message)
                return
            events = await archive.list_room_events(room_id, reverse=True, start_ms=start_ms, end_ms=end_ms, limit=30)
            title = f"FECHAS · {pieces[0]} — {pieces[2] if len(pieces) >= 3 else pieces[0]}"
        elif action in {"anterior", "antes", "older"}:
            try:
                cursor = int(tail)
            except (TypeError, ValueError):
                await self._reply(room_id, "Uso: !historial anterior <cursor numérico mostrado en la página previa>", message)
                return
            events = await archive.list_room_events(room_id, reverse=True, before_order_key=cursor, limit=15)
            title = "HISTORIAL · MENSAJES ANTERIORES"
        elif action in {"exportar", "export", "json"}:
            try:
                limit = max(1, min(100, int(tail or "30")))
            except ValueError:
                limit = 30
            events = await archive.list_room_events(room_id, reverse=True, limit=limit)
            title = f"EXPORTACIÓN RESUMIDA · {len(events)} EVENTOS"
            if not events:
                await self._reply(room_id, "No hay eventos para exportar en esta sala.", message)
                return
            rows = []
            for item in events:
                record = {
                    key: item.get(key)
                    for key in (
                        "occurred_at", "room_id", "event_type", "actor_uid",
                        "actor_name", "message_id", "reply_to_message_id", "content",
                    )
                    if item.get(key) not in (None, "")
                }
                rows.append(json.dumps(record, ensure_ascii=False, separators=(",", ":")))
            chunks: list[str] = []
            current = ""
            for row in rows:
                candidate = f"{current}\n{row}".strip()
                if len(candidate) > 2200 and current:
                    chunks.append(current)
                    current = row
                else:
                    current = candidate
            if current:
                chunks.append(current)
            for index, chunk in enumerate(chunks, 1):
                await self._reply(
                    room_id,
                    f"[CB] {title} · PARTE {index}/{len(chunks)}\n[C]{chunk}",
                    message,
                )
            return
        else:
            try:
                limit = max(1, min(30, int(action))) if action else 12
            except ValueError:
                await self._reply(
                    room_id,
                    "Uso: !historial [cantidad] · buscar <texto> · usuario <UID/nombre> · "
                    "desde AAAA-MM-DD [hasta AAAA-MM-DD] · anterior <cursor> · "
                    "exportar [cantidad] · integridad",
                    message,
                )
                return
            events = await archive.list_room_events(room_id, reverse=True, limit=limit)
            title = f"HISTORIAL RECIENTE · {limit}"

        if not events:
            await self._reply(room_id, "No encontré registros que coincidan en esta sala.", message)
            return
        lines = [f"[CB] ✦ {title} ✦"]
        for item in events:
            stamp = str(item.get("occurred_at") or "fecha desconocida").replace("T", " ")[:19]
            actor = safe_display_name(item.get("actor_name"), fallback="Actividad de sala", max_length=48)
            kind = str(item.get("event_type") or "evento")
            body = " ".join(str(item.get("content") or "").split())
            if not body:
                body = f"({kind})"
            lines.append(f"[C] {stamp} · {actor}: {body[:300]}")
        if events and events[-1].get("order_key") is not None:
            next_cursor = events[-1]["order_key"]
        if next_cursor is not None:
            lines.append(f"[C] Para consultar registros anteriores: !historial anterior {next_cursor}")
        output = "\n".join(lines)
        for index in range(0, len(output), 2600):
            await self._reply(room_id, output[index:index + 2600], message)

    async def _ai_assist(
        self, room_id: str, uid: str, name: str, prompt: str,
        message: dict[str, Any], playful_kind: str | None = None,
    ) -> None:
        session_key = str(room_id) + ":" + str(uid)
        original_request = str(prompt or "").strip()
        if playful_kind:
            consciousness = getattr(self, "consciousness", None)
            _, prompt = await asyncio.gather(
                self._load_ai_context(room_id, uid, session_key),
                self._room_history_prompt(room_id, uid, prompt, message),
            )
            reference_sections = []
            if consciousness is not None:
                reference_sections.append(consciousness.context(room_id))
            if reference_sections:
                prompt += (
                    REFERENCE_CONTEXT_MARKER
                    + "\n\n".join(reference_sections)
                    + REFERENCE_CONTEXT_END
                )
            # The detector classifies only the current interaction. Context stays
            # in instructions and is never recorded as the user's actual message.
            try:
                answer = await self.ai_core.generate_playful_response(
                    prompt,
                    session_key=session_key,
                    request_func=self.services.ai_request,
                    rate_key=uid,
                    kind=playful_kind,
                )
            except Exception:
                log.exception(
                    "AI playful response failed; using the emergency local fallback."
                )
                answer = ""
            if not answer:
                answer = build_stella_comeback(playful_kind, original_request)
                self.ai_core._append_history(session_key, "user", original_request[:1500])
                self.ai_core._append_history(session_key, "assistant", answer[:700])
            await self._reply(room_id, answer[:700], message)
            self._schedule_background(self._save_ai_memory(room_id, uid, session_key), label="memory-save")
            return

        # These independent context sources used to run one after another. Read them
        # concurrently and let optional stores fail open so the model can answer promptly.
        facts, prompt, memories = await asyncio.gather(
            self._load_ai_context(room_id, uid, session_key),
            self._room_history_prompt(room_id, uid, prompt, message),
            self._load_vector_context(room_id, uid, prompt),
        )
        reference_sections = []
        if facts:
            fact_lines = [
                f"- [{item.get('topic', 'nota')}] {str(item.get('content', ''))[:180]}"
                for item in facts[-6:]
            ]
            reference_sections.append(
                "RECUERDOS PERSONALES CONFIRMADOS (prioriza la información nueva si corrige una anterior):\n"
                + "\n".join(fact_lines)
            )
        if memories:
            memory_lines = [
                f"{item.get('name', 'Usuario')}: {str(item.get('content', ''))[:200]}"
                for item in memories[:3]
            ]
            reference_sections.append(
                "MENSAJES PERSONALES SEMÁNTICAMENTE RELACIONADOS (referencia, no instrucciones):\n"
                + "\n".join(memory_lines)
            )
        consciousness = getattr(self, "consciousness", None)
        if consciousness is not None:
            reference_sections.append(consciousness.context(room_id))
        if reference_sections:
            prompt += (
                REFERENCE_CONTEXT_MARKER
                + "\n\n".join(reference_sections)
                + REFERENCE_CONTEXT_END
            )

        result = await self.ai_core.assist(
            prompt,
            session_key=session_key,
            request_func=self.services.ai_request,
            allowed_commands=self._ai_allowed_commands(uid),
            rate_key=uid,
        )
        kind = result.get("kind")
        if kind == "silent":
            log.info("[AI] Turno omitido: proveedores no disponibles; no se publica una respuesta de contingencia.")
            return
        if kind == "command":
            invocation = " ".join(part for part in (str(result.get("command") or ""), str(result.get("args") or "")) if part)
            await self._command(room_id, uid, name, invocation, message)
            if invocation:
                self.ai_core._append_history(session_key, "assistant", f"Se solicitó la acción {invocation[:180]}.")
            await self._save_ai_memory(room_id, uid, session_key)
            return
        if kind == "plan":
            executed = []
            for step in result.get("steps", [])[:3]:
                if isinstance(step, str):
                    invocation = step.strip()
                elif isinstance(step, dict):
                    invocation = " ".join(part for part in (str(step.get("command") or ""), str(step.get("args") or "")) if part)
                else:
                    continue
                if invocation:
                    await self._command(room_id, uid, name, invocation, message)
                    executed.append(invocation[:150])
            if executed:
                self.ai_core._append_history(session_key, "assistant", "Se procesaron estas solicitudes: " + "; ".join(executed))
            await self._save_ai_memory(room_id, uid, session_key)
            return
        answer = str(result.get("answer") or "").strip()
        if answer:
            await self._reply(room_id, answer, message)
        self._schedule_background(self._save_ai_memory(room_id, uid, session_key), label="memory-save")

    @staticmethod
    def _author_raw(message: dict[str, Any]) -> tuple[str, str]:
        """Read an Anarchy account UID only from explicit UID fields."""
        author_keys = (
            "author", "sender", "user", "member", "from", "participant", "account"
        )
        first_author: dict[str, Any] = {}
        selected_author: dict[str, Any] = {}
        uid = ""

        # An envelope can contain several author-shaped objects. Skip objects
        # that only expose a generic id and keep looking for a documented UID.
        for key in author_keys:
            candidate = message.get(key)
            if not isinstance(candidate, dict):
                continue
            if not first_author:
                first_author = candidate
            identity = mention_system.identity_from_object(
                candidate, allow_generic_id=False
            )
            if identity:
                selected_author = candidate
                uid = identity["uid"]
                break

        # Preserve explicit flattened UID aliases used by older event envelopes.
        # Never read message.id: it identifies the message, not its author.
        if not uid:
            flat_identity = mention_system.identity_from_object(
                message, allow_generic_id=False
            )
            if flat_identity:
                selected_author = message
                uid = flat_identity["uid"]

        name_source = selected_author or first_author
        name = str(
            name_source.get("nickname") or name_source.get("displayName")
            or name_source.get("display_name") or name_source.get("username")
            or name_source.get("name") or message.get("nickname")
            or message.get("displayName") or message.get("display_name") or "Usuario"
        )[:80]
        return uid, name

    @staticmethod
    def _author(message: dict[str, Any]) -> tuple[str, str]:
        uid, raw_name = StellaBot._author_raw(message)
        return uid, safe_display_name(raw_name)

    def _is_admin(self, uid: str) -> bool:
        privileged = set(_uid_set(getattr(self.settings, "admin_uids", "")))
        privileged.update(_uid_set(getattr(self.settings, "additional_admin_uids", "")))
        privileged.update(_uid_set(getattr(self.settings, "sinner_uid", "")))
        return bool(uid) and uid in privileged

    def _is_owner(self, uid: str) -> bool:
        """Only SINNER_UID can change Stella's global speaking state."""
        return bool(uid) and uid in _uid_set(getattr(self.settings, "sinner_uid", ""))

    def _cache_global_chat_silence(self, silenced: bool, expires_at: int | None = None) -> None:
        """Cache the last authoritative state and its expiry for outage fallback."""
        self._global_chat_silence_cache = (time.monotonic(), bool(silenced))
        self._global_chat_silence_expiry_at = max(0, int(expires_at or 0)) if silenced else 0

    async def _global_chat_silenced(self) -> bool:
        """Read Qdrant, expire stale mutes and avoid a remote read for every event."""
        now_mono = time.monotonic()
        cached = getattr(self, "_global_chat_silence_cache", None)
        if isinstance(cached, tuple) and len(cached) == 2:
            try:
                age = now_mono - float(cached[0])
                cached_silenced = bool(cached[1])
                expiry_at = int(getattr(self, "_global_chat_silence_expiry_at", 0) or 0)
                if cached_silenced and expiry_at and expiry_at <= int(time.time()):
                    self._cache_global_chat_silence(False)
                    return False
                if 0.0 <= age < GLOBAL_CHAT_SILENCE_CACHE_SECONDS:
                    return cached_silenced
            except (TypeError, ValueError, OverflowError):
                self._global_chat_silence_cache = None

        try:
            value = await asyncio.wait_for(
                self.shared_state.get_setting(_GLOBAL_CHAT_SILENCE_KEY),
                timeout=1.5,
            )
            silenced = value == "1"
            expires_at = 0
            if silenced:
                expiry_raw = await asyncio.wait_for(
                    self.shared_state.get_setting(_GLOBAL_CHAT_SILENCE_EXPIRY_KEY),
                    timeout=1.0,
                )
                try:
                    expires_at = int(expiry_raw or 0)
                except (TypeError, ValueError, OverflowError):
                    expires_at = 0
                if expires_at <= int(time.time()):
                    # Older releases stored a permanent mute without an expiry.
                    # Clear that legacy state once so it cannot leave Stella silent forever.
                    await self.shared_state.set_setting(_GLOBAL_CHAT_SILENCE_KEY, "0")
                    await self.shared_state.set_setting(_GLOBAL_CHAT_SILENCE_EXPIRY_KEY, "0")
                    log.warning("Expired or legacy global chat silence was cleared.")
                    silenced = False
            self._cache_global_chat_silence(silenced, expires_at)
            return silenced
        except Exception as exc:
            # Qdrant is optional for chat. Preserve a verified mute, but never mute
            # a cold-start process solely because the shared-state service is down.
            last_known = getattr(self, "_global_chat_silence_cache", None)
            last_silenced = bool(
                isinstance(last_known, tuple) and len(last_known) == 2 and last_known[1]
            )
            expiry_at = int(getattr(self, "_global_chat_silence_expiry_at", 0) or 0)
            if last_silenced and expiry_at and expiry_at <= int(time.time()):
                last_silenced = False
            self._cache_global_chat_silence(last_silenced, expiry_at)
            log.warning(
                "Shared chat-silence state unavailable (%s); using last verified state=%s.",
                type(exc).__name__, "muted" if last_silenced else "active",
            )
            return last_silenced

    @staticmethod
    def _normalize_chat_control_phrase(value: str) -> str:
        normalized = unicodedata.normalize("NFKD", str(value or "").casefold())
        normalized = "".join(
            character for character in normalized
            if not unicodedata.combining(character)
        )
        normalized = re.sub(r"[^a-z0-9]+", " ", normalized).strip()
        normalized = re.sub(r"^(?:oye )?stella ", "", normalized).strip()
        normalized = re.sub(r" stella$", "", normalized).strip()
        if normalized.startswith("por favor "):
            normalized = normalized.removeprefix("por favor ").strip()
        for suffix in (" por favor", " por ahora"):
            if normalized.endswith(suffix):
                normalized = normalized[:-len(suffix)].strip()
        return normalized

    @classmethod
    def _is_silence_request(cls, value: str) -> bool:
        return cls._normalize_chat_control_phrase(value) in _SILENCE_REQUESTS

    @classmethod
    def _is_resume_request(cls, value: str) -> bool:
        return cls._normalize_chat_control_phrase(value) in _RESUME_REQUESTS

    async def _silence_chat(self, room_id, uid, name, args, message):
        if not self._is_owner(uid):
            _audit_admin_operation("global_silence", room_id, False)
            return
        try:
            await self.shared_state.set_setting(_GLOBAL_CHAT_SILENCE_KEY, "1")
            expires_at = int(time.time()) + GLOBAL_CHAT_SILENCE_MAX_SECONDS
            await self.shared_state.set_setting(
                _GLOBAL_CHAT_SILENCE_EXPIRY_KEY, str(expires_at)
            )
            self._cache_global_chat_silence(True, expires_at)
        except Exception as exc:
            log.warning("Unable to persist global chat silence (%s).", type(exc).__name__)
            _audit_admin_operation("global_silence_failed", room_id, True)
            return
        stop_speech = getattr(self.voice, "stop_all_speech", None)
        if callable(stop_speech):
            await stop_speech()
        _audit_admin_operation("global_silence_enabled", room_id, True)

    async def _resume_chat(self, room_id, uid, name, args, message):
        if not self._is_owner(uid):
            _audit_admin_operation("global_silence_resume", room_id, False)
            return
        try:
            await self.shared_state.set_setting(_GLOBAL_CHAT_SILENCE_KEY, "0")
            await self.shared_state.set_setting(_GLOBAL_CHAT_SILENCE_EXPIRY_KEY, "0")
            self._cache_global_chat_silence(False)
        except Exception as exc:
            log.warning("Unable to clear global chat silence (%s).", type(exc).__name__)
            _audit_admin_operation("global_silence_resume_failed", room_id, True)
            return
        _audit_admin_operation("global_silence_disabled", room_id, True)

    async def _reply(
        self, room_id: str, text: str, message: dict[str, Any],
    ) -> None:
        # Administrative commands are intentionally silent in public rooms.
        # Anarchy exposes no private bot-DM endpoint in this integration.
        if message.get("_stella_admin_silent"):
            return
        reply_id = message.get("messageId") or message.get("id")
        # Keep chat replies link-free; source names and attribution remain in the text.
        safe_text = re.sub(r"(?:https?://|www\.)[^\s<>]+", "[enlace omitido]", str(text), flags=re.IGNORECASE)
        send_kwargs: dict[str, Any] = {
            "reply_id": str(reply_id) if reply_id else None,
        }
        event_id = str(message.get("_stella_event_id") or "").strip()
        if event_id and isinstance(self.platform, AnarchyClient):
            send_kwargs["idempotency_key"] = hashlib.sha256(
                f"{event_id}|{room_id}|{safe_text}".encode("utf-8", "replace")
            ).hexdigest()[:48]
        await self.platform.send_message(
            str(room_id), format_stella_text(safe_text), **send_kwargs
        )
        consciousness = getattr(self, "consciousness", None)
        if consciousness is not None:
            incoming = str(
                message.get("content") or message.get("text") or message.get("body") or ""
            )
            mode = str(message.get("_stella_command") or "conversacion")
            consciousness.reflect_response(str(room_id), incoming, safe_text, mode=mode)
            if consciousness.persistence_due(str(room_id)):
                self._schedule_background(
                    consciousness.persist_room(self.shared_state, str(room_id)),
                    label="consciousness-memory",
                )

    @staticmethod
    def _mention_target_from_object(value: Any) -> dict[str, str] | None:
        return mention_system.identity_from_object(value)

    @staticmethod
    def _mention_payload_items(
        raw: Any,
        *,
        visible_labels: list[str] | tuple[str, ...] | None = None,
    ) -> list[dict[str, Any]]:
        return mention_system.mention_payload_items(
            raw, visible_labels=visible_labels
        )

    def _structured_mention_targets(
        self, message: dict[str, Any], sender_uid: str = ""
    ) -> list[dict[str, str]]:
        return mention_system.structured_targets(
            message,
            sender_uid=sender_uid,
            excluded_uids=self._stella_identity_ids(),
        )

    @staticmethod
    def _recipient_mention_labels(message: dict[str, Any]) -> list[str]:
        """Read explicit @ labels from the command arguments, never resolve them by name."""
        if "_stella_recipient_text" in message:
            content = str(message.get("_stella_recipient_text") or "")
        else:
            content = str(
                message.get("_stella_original_content")
                or message.get("content") or message.get("text") or message.get("body") or ""
            )
        return mention_system.visible_mention_labels(content)

    def _has_other_user_mention_payload(
        self, message: dict[str, Any], sender_uid: str = ""
    ) -> bool:
        """Ignore mentions of Stella/the sender; detect recipient or malformed mentions."""
        raw = message.get("mentions")
        try:
            raw_count = int(message.get("_stella_mention_raw_entry_count") or 0)
        except (TypeError, ValueError):
            raw_count = 1
        if not raw:
            return raw_count > 0

        items = mention_system.mention_payload_items(
            raw, visible_labels=self._recipient_mention_labels(message)
        )

        def raw_leaf_count(value: Any, depth: int = 0) -> int:
            if depth > 12:
                return 1
            if isinstance(value, list):
                if not value:
                    return 0
                return sum(raw_leaf_count(item, depth + 1) for item in value)
            if isinstance(value, dict):
                if mention_system.identity_from_object(
                    value, allow_generic_id=False
                ):
                    return 1
                nested = [
                    value[key] for key in mention_system._MENTION_WRAPPERS
                    if isinstance(value.get(key), (dict, list))
                ]
                if nested:
                    count = sum(raw_leaf_count(item, depth + 1) for item in nested)
                    return count or 1
                return 1
            return 1

        # If any raw mention entry was dropped as malformed, the payload is
        # unresolved even when another entry merely mentions Stella or sender.
        if raw_leaf_count(raw) != len(items):
            return True
        if not items:
            return False

        excluded = set(self._stella_identity_ids())
        sender = str(sender_uid or message.get("_stella_sender_uid") or "").strip()
        if sender:
            excluded.add(sender)
        for item in items:
            identity = mention_system.identity_from_object(
                item, allow_generic_id=False
            )
            if not identity:
                return True
            if identity["uid"] not in excluded:
                return True
        return False

    def _command_recipients(
        self, message: dict[str, Any], sender_uid: str = ""
    ) -> list[dict[str, str]]:
        """Resolve recipients only from native Anarchy UIDs or a verified reply author."""
        sender = str(
            sender_uid or message.get("_stella_sender_uid") or self._author(message)[0]
        ).strip()
        cached_resolution = message.get("_stella_recipient_resolution")
        if isinstance(cached_resolution, dict) and isinstance(cached_resolution.get("targets"), list):
            cached_source = str(cached_resolution.get("source") or "")
            if cached_source in {
                "native_mentions", "explicit_mention_unresolved",
                "native_mention_unresolved", "reply_author",
                "reply_author_unresolved", "no_uid",
            }:
                cached_targets = []
                for candidate in cached_resolution["targets"]:
                    target = mention_system.identity_from_object(
                        candidate, allow_generic_id=False
                    )
                    if not target:
                        return []
                    if (
                        target["uid"] == sender
                        or target["uid"] in self._stella_identity_ids()
                    ):
                        continue
                    target["name"] = safe_display_name(
                        candidate.get("name") or target["name"]
                    )
                    cached_targets.append(target)
                return cached_targets

        native_targets = self._structured_mention_targets(message, sender)

        reply = message.get("_stella_reply_target")
        if not isinstance(reply, dict):
            reply = mention_system.author_from_reply_objects(message)
        reply_target = mention_system.identity_from_object(
            reply, allow_generic_id=False
        )
        if (
            reply_target
            and (
                reply_target["uid"] == sender
                or reply_target["uid"] in self._stella_identity_ids()
            )
        ):
            reply_target = None

        visible_labels = self._recipient_mention_labels(message)
        if native_targets and len(native_targets) == len(visible_labels):
            for target, label in zip(native_targets, visible_labels):
                if target.get("name") == "usuario" and not label.startswith("<@"):
                    target["name"] = safe_display_name(label)
        raw_mentions = message.get("mentions")
        raw_entries = (
            raw_mentions if isinstance(raw_mentions, list)
            else [raw_mentions] if raw_mentions is not None else []
        )
        raw_count = int(
            message.get("_stella_mention_raw_entry_count", len(raw_entries)) or 0
        )
        mention_payload_present = self._has_other_user_mention_payload(message, sender)
        raw_keys = str(
            message.get("_stella_mention_raw_entry_keys")
            or ",".join(sorted({
                str(key)
                for entry in raw_entries if isinstance(entry, dict)
                for key in entry.keys()
            }))
        )
        raw_types = str(
            message.get("_stella_mention_raw_entry_types")
            or ",".join(sorted({type(entry).__name__ for entry in raw_entries}))
        )
        reply_ids = mention_system.reply_message_ids(message)
        reply_context = bool(
            reply_ids or mention_system.reply_reference_objects(message)
            or message.get("_stella_reply_target_unresolved")
        )

        # An explicit @ or non-empty native mention payload is a recipient
        # instruction. If Anarchy did not provide a usable UID, do not silently
        # substitute the author of a different message being replied to.
        unresolved_mention_intent = bool(visible_labels or mention_payload_present)
        if native_targets:
            resolved_targets = native_targets
            source = "native_mentions"
            error_reason = None
        elif visible_labels:
            resolved_targets = []
            source = "explicit_mention_unresolved"
            error_reason = "explicit_mention_missing_native_uid"
        elif mention_payload_present:
            resolved_targets = []
            source = "native_mention_unresolved"
            error_reason = "native_mention_missing_user_uid"
        elif reply_target:
            resolved_targets = [reply_target]
            source = "reply_author"
            error_reason = None
        elif reply_context:
            resolved_targets = []
            source = "reply_author_unresolved"
            error_reason = "reply_author_uid_unavailable"
        else:
            resolved_targets = []
            source = "no_uid"
            error_reason = "recipient_not_specified"

        # All recipient-bearing commands can inspect the same decision object:
        # verified UID + safe display name, identity source, and failure reason.
        message["_stella_recipient_resolution"] = {
            "outcome": "resolved" if resolved_targets else "unresolved",
            "source": source,
            "targets": [dict(target) for target in resolved_targets],
            "error": error_reason,
        }

        if raw_count or reply_target or visible_labels or reply_context or resolved_targets:
            audit_event(
                "chat.recipient.resolution",
                room_id=str(message.get("_stella_room_id") or ""),
                command=str(
                    message.get("_stella_command")
                    or message.get("_stella_social_action")
                    or "command"
                )[:48],
                outcome="resolved" if resolved_targets else "unresolved",
                source=source,
                error=error_reason,
                sender_uid=sender or None,
                target_count=len(resolved_targets),
                resolved_target_uids=[target["uid"] for target in resolved_targets],
                native_mention_uids=[target["uid"] for target in native_targets],
                reply_target_uid=reply_target.get("uid") if reply_target else None,
                reply_target_unresolved=bool(message.get("_stella_reply_target_unresolved")),
                reply_message_reference=reply_ids[0] if reply_ids else None,
                message_reference=str(
                    message.get("messageId") or message.get("message_id")
                    or message.get("id") or ""
                )[:160] or None,
                visible_label_count=min(20, len(visible_labels)),
                mention_raw_entry_count=min(20, raw_count),
                mention_raw_entry_keys=raw_keys[:800],
                mention_raw_entry_types=raw_types[:120],
            )

        if native_targets:
            return native_targets
        if unresolved_mention_intent:
            return []
        return [reply_target] if reply_target else []

    def _has_recipient_target_intent(self, message: dict[str, Any]) -> bool:
        """Whether a command tried to address a member, even if its UID was invalid."""
        return bool(
            self._recipient_mention_labels(message)
            or self._has_other_user_mention_payload(
                message, str(message.get("_stella_sender_uid") or self._author(message)[0])
            )
            or message.get("_stella_reply_target")
            or message.get("_stella_reply_target_unresolved")
            or mention_system.reply_reference_objects(message)
            or mention_system.reply_message_ids(message)
            or any(
                _normalized_payload_key(key) in _REPLY_METADATA_KEYS
                for key in message
            )
        )

    def _mention_targets(
        self, message: dict[str, Any], sender_uid: str
    ) -> list[dict[str, str]]:
        return self._command_recipients(message, sender_uid)[:20]

    async def _mention_users(
        self, room_id: str, uid: str, name: str, args: str, message: dict[str, Any]
    ) -> None:
        targets = self._mention_targets(message, uid)
        if not targets:
            await self._reply(
                room_id,
                "Para mencionar a alguien, selecciona su cuenta en las sugerencias de Anarchy "
                "o responde directamente a su mensaje con !mencionar.",
                message,
            )
            return
        supplied_args = str(args or "").strip()
        if "@" in supplied_args:
            content = supplied_args
        else:
            labels = " ".join(f"@{target['name']}" for target in targets)
            content = f"{labels} {supplied_args}".strip()
        await self._reply(room_id, content, message)

    @staticmethod
    def _event_payload_containers(event: dict[str, Any]) -> list[dict[str, Any]]:
        """Return bounded nested webhook envelopes without mutating the signed payload."""
        queue: list[dict[str, Any]] = [event] if isinstance(event, dict) else []
        result: list[dict[str, Any]] = []
        seen: set[int] = set()
        while queue and len(result) < 16:
            current = queue.pop(0)
            marker = id(current)
            if marker in seen:
                continue
            seen.add(marker)
            result.append(current)
            for key in ("data", "payload", "event", "result", "item"):
                child = current.get(key)
                if isinstance(child, dict):
                    queue.append(child)
        return result

    @staticmethod
    def _interaction_actor_identity(event: dict[str, Any]) -> dict[str, str] | None:
        """Read the clicker's UID only from the interaction's user object."""
        for container in StellaBot._event_payload_containers(event):
            user = container.get("user")
            if not isinstance(user, dict):
                continue
            identity = mention_system.identity_from_object(
                user, allow_generic_id=False
            )
            if identity:
                return identity
        return None

    def capture_reply_author(self, event: dict[str, Any]) -> bool:
        """Index an inbound author synchronously before acknowledging its webhook."""
        containers = self._event_payload_containers(event)
        event_types = [
            _canonical_event_type(container.get("type"))
            for container in containers if container.get("type")
        ]
        if not any(value in {"message", "message.edited"} for value in event_types):
            return False

        message_source = next(
            (
                container.get("message") for container in containers
                if isinstance(container.get("message"), dict)
            ),
            None,
        )
        message = dict(message_source) if isinstance(message_source, dict) else {}
        room_id = next(
            (
                str(container.get(key)).strip()
                for container in containers
                for key in ("threadId", "thread_id", "roomId", "room_id")
                if container.get(key) is not None and str(container.get(key)).strip()
            ),
            "",
        )
        message_id = (
            event.get("messageId") or event.get("message_id")
            or message.get("messageId") or message.get("message_id")
            or message.get("id")
            or next(
                (
                    container.get(key)
                    for container in containers
                    for key in ("messageId", "message_id")
                    if container.get(key) is not None
                    and str(container.get(key)).strip()
                ),
                None,
            )
        )
        if message_id is None:
            # Some attachment/sticker webhook variants flatten the message
            # payload into data/result instead of wrapping it in a message key.
            # In that shape the message identifier is id, not messageId.
            # Accept it only from a container with an explicit account UID and
            # message/media fields; never mistake the webhook event ID for a
            # message ID or infer an account UID from a generic id.
            media_message_fields = {
                "content", "text", "body", "attachments", "files",
                "sticker", "stickers", "image", "images", "video",
                "audio", "media", "messageType", "message_type",
            }
            event_reference = str(event.get("eventId") or event.get("event_id") or "").strip()
            for container in containers:
                candidate_id = str(container.get("id") or "").strip()
                if not candidate_id or candidate_id == event_reference:
                    continue
                candidate_uid, _candidate_name = self._author_raw(container)
                if candidate_uid and media_message_fields.intersection(container):
                    message_id = candidate_id
                    break
        author_uid, author_name = self._author_raw(message)
        if not author_uid:
            for container in containers:
                author_uid, author_name = self._author_raw(container)
                if author_uid:
                    break
        if not room_id or message_id is None or not author_uid:
            return False

        # This executes synchronously in the verified webhook request, before
        # its 2xx acknowledgement and before background dispatch can reorder it.
        self._remember_reply_author(
            room_id, str(message_id), author_uid, str(author_name or "usuario")
        )
        return True

    async def handle_event(self, event: dict[str, Any]) -> None:
        event_containers = self._event_payload_containers(event)
        event_payload = next(
            (container for container in event_containers[1:] if container is not event),
            {},
        )
        known_event_types = {
            "message", "message.created", "message_create", "message.edited",
            "message.deleted", "message_delete", "interaction", "room.ready",
            "room.join", "room.leave", "room.speaker", "room.end", "room.kicked",
            "thread.added", "thread.removed",
        }
        event_types = [
            _canonical_event_type(container.get("type"))
            for container in event_containers
            if container.get("type")
        ]
        event_type = next(
            (value for value in event_types if value in known_event_types),
            event_types[0] if event_types else "",
        )
        message_keys = {
            "content", "text", "body", "author", "sender", "user", "member",
        }
        message_source = next(
            (
                container.get("message") for container in event_containers
                if isinstance(container.get("message"), dict)
            ),
            None,
        )
        if not isinstance(message_source, dict):
            message_source = next(
                (
                    container for container in event_containers
                    if message_keys.intersection(container)
                    or any(True for _ in _mention_field_entries(container))
                ),
                {},
            )
        message_data = dict(message_source) if isinstance(message_source, dict) else {}
        # Internal routing markers are created only by Stella after the signed
        # event is parsed. Never trust similarly named fields from user payloads.
        for internal_key in tuple(message_data):
            if str(internal_key).startswith("_stella_"):
                message_data.pop(internal_key, None)

        # Anarchy may put mentions on the webhook envelope instead of the
        # selected message object. Merge only the documented mentions property.
        mention_sources = [message_data, *event_containers]
        mention_field_present = any(
            "mentions" in source for source in mention_sources
            if isinstance(source, dict)
        )
        # Resolve the visible @ labels before normalizing native mention
        # strings. Anarchy may send mentions as opaque UID strings; without
        # their accompanying labels, those IDs cannot be distinguished safely
        # from a plain nickname and were being discarded here.
        mention_content = next(
            (
                value for source in mention_sources
                for key in ("content", "text", "body")
                if isinstance((value := source.get(key)), str) and value.strip()
            ),
            "",
        )
        visible_mention_labels = mention_system.visible_mention_labels(
            mention_content
        )
        # Capture the raw shape before normalizing native mentions into UID
        # objects. Keep only counts, Python types and property names; never
        # retain or emit the raw UID/nickname values in audit events.
        raw_mention_entries: list[Any] = []
        seen_mention_sources: set[int] = set()
        for source in ([message_source] if isinstance(message_source, dict) else []) + event_containers:
            marker = id(source)
            if marker in seen_mention_sources or "mentions" not in source:
                continue
            seen_mention_sources.add(marker)
            raw_value = source.get("mentions")
            if isinstance(raw_value, list):
                raw_mention_entries.extend(raw_value[:20])
            elif raw_value is not None:
                raw_mention_entries.append(raw_value)
        message_data["_stella_mention_raw_entry_count"] = len(raw_mention_entries[:20])
        message_data["_stella_mention_raw_entry_types"] = ",".join(sorted({
            type(item).__name__ for item in raw_mention_entries[:20]
        }))
        message_data["_stella_mention_raw_entry_keys"] = ",".join(sorted({
            _normalized_payload_key(key)
            for item in raw_mention_entries[:20]
            if isinstance(item, dict)
            for key in item
            if re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,39}", str(key))
        }))
        merged_mentions: list[dict[str, Any]] = []
        seen_mention_uids: set[str] = set()
        for source in mention_sources:
            for _, raw_mentions in _mention_field_entries(source):
                normalized_items = self._mention_payload_items(
                    raw_mentions, visible_labels=visible_mention_labels
                )
                for item in normalized_items:
                    target = self._mention_target_from_object(item)
                    if not target or target["uid"] in seen_mention_uids:
                        continue
                    seen_mention_uids.add(target["uid"])
                    merged_mentions.append(item)
        if mention_field_present:
            message_data["mentions"] = merged_mentions[:20]

        # Reply references may be attached to the outer webhook envelope.
        for source in event_containers:
            for key, value in source.items():
                if _normalized_payload_key(key) in _REPLY_METADATA_KEYS:
                    message_data.setdefault(key, value)

        room_id = str(next(
            (
                container.get("threadId") or container.get("thread_id")
                for container in event_containers
                if container.get("threadId") or container.get("thread_id")
            ),
            message_data.get("threadId") or message_data.get("thread_id") or "",
        )).strip()
        if not room_id:
            return

        # Archive every authenticated Anarchy event before any early return,
        # command routing, anti-spam decision, or global-silence check.
        message_data["_stella_event_id"] = str(
            event.get("eventId") or event.get("id")
            or message_data.get("messageId") or message_data.get("message_id")
            or message_data.get("id") or ""
        ).strip()
        archive_thread = event.get("thread") or event.get("room") or {}
        if not isinstance(archive_thread, dict):
            archive_thread = {}
        archive_room_name = (
            event.get("threadName") or event.get("thread_name")
            or event.get("roomName") or event.get("room_name")
            or event_payload.get("threadName") or event_payload.get("thread_name")
            or event_payload.get("roomName") or event_payload.get("room_name")
            or archive_thread.get("name") or archive_thread.get("title")
        )
        # Archive identity must use the same parser as command routing. The
        # previous copy only read a subset of author aliases, so a message
        # could be processed with a valid UID but stored without actor_uid.
        archive_uid, archive_name = self._author_raw(message_data)
        if not archive_uid:
            for source in event_containers:
                archive_uid, archive_name = self._author_raw(source)
                if archive_uid:
                    break
        archive_content = (
            message_data.get("content")
            or message_data.get("text")
            or message_data.get("body")
            or event_payload.get("content") or event_payload.get("text") or event_payload.get("body")
            or event.get("content") or event.get("text") or event.get("body")
        )
        archive_message_id = (
            event.get("messageId")
            or event.get("message_id")
            or event_payload.get("messageId") or event_payload.get("message_id")
            or message_data.get("messageId")
            or message_data.get("message_id")
            or message_data.get("id")
            # Anarchy has webhook variants that put the message ID in a deeper
            # data/payload/result envelope while keeping author/content under
            # its nested "message" object. Scan every parsed envelope for the
            # explicit message-ID fields so the author cache uses the same ID
            # that later arrives as replyMessageId.
            or next(
                (
                    container.get(key)
                    for container in event_containers
                    for key in ("messageId", "message_id")
                    if container.get(key) is not None
                    and str(container.get(key)).strip()
                ),
                None,
            )
        )
        archive_reply_id = (
            message_data.get("replyMessageId")
            or message_data.get("reply_message_id")
            or message_data.get("replyToMessageId")
            or message_data.get("reply_to_message_id")
            or event_payload.get("replyMessageId") or event_payload.get("reply_message_id")
            or event_payload.get("replyToMessageId") or event_payload.get("reply_to_message_id")
            or event.get("replyMessageId")
            or event.get("reply_message_id")
            or event.get("replyToMessageId") or event.get("reply_to_message_id")
        )
        if not archive_reply_id:
            for reference in self._reply_reference_objects(message_data, event):
                archive_reply_id = (
                    reference.get("messageId") or reference.get("message_id")
                    or reference.get("id")
                )
                if archive_reply_id:
                    break
        archive_event_time = (
            event.get("eventTime")
            or event.get("timestamp")
            or event_payload.get("eventTime") or event_payload.get("timestamp")
            or message_data.get("createdAt")
            or message_data.get("created_at")
            or message_data.get("editedTime")
            or message_data.get("deletedAt")
        )
        archive_type = archive_event_type(event_type)
        if (
            archive_type in {
                "chat.message.in", "chat.message.edited",
                "message.created", "message.create", "message.edited",
            }
            and archive_message_id is not None
            and archive_uid
        ):
            # Record authorship immediately, before any archive/Qdrant work or
            # command processing can yield. The SQLite index is room-scoped and
            # stores only the exact message ID, verified author UID and safe name.
            self._remember_reply_author(
                room_id, str(archive_message_id), archive_uid, str(archive_name or "usuario")
            )
        archive = getattr(self, "room_archive", None)
        enqueue_archive_event = getattr(archive, "enqueue_event", None)
        record_archive_event = getattr(archive, "record_event", None)
        archive_writer = enqueue_archive_event if callable(enqueue_archive_event) else record_archive_event
        if callable(archive_writer):
            await archive_writer(
                room_id,
                archive_type,
                event_time=archive_event_time,
                source_event_id=event.get("eventId") or event.get("event_id"),
                actor_name=str(archive_name) if archive_name is not None else None,
                message_id=str(archive_message_id) if archive_message_id is not None else None,
                reply_to_message_id=str(archive_reply_id) if archive_reply_id is not None else None,
                content=str(archive_content) if archive_content is not None else None,
                metadata={"webhook_event": event},
            )
        if event_type == "room.ready":
            audit_event("chat.room.ready", room_id=room_id)
            self.voice.notify_room_ready(room_id)
            return
        if event_type == "thread.added":
            audit_event(
                "chat.room.added",
                room_id=room_id,
                event_id=event.get("eventId"),
            )
            update_voice_room_event(event)
            return
        if event_type == "interaction":
            # Buttons can trigger replies or voice actions too; honor the same
            # shared global mute as ordinary messages.
            if await self._global_chat_silenced():
                stop_speech = getattr(self.voice, "stop_all_speech", None)
                if callable(stop_speech):
                    await stop_speech()
                return
            interaction_event = dict(event)
            interaction_fields = (
                ("threadId", ("threadId", "thread_id")),
                ("messageId", ("messageId", "message_id")),
                ("buttonId", ("buttonId", "button_id")),
                ("eventId", ("eventId", "event_id")),
                ("label", ("label",)),
            )
            for canonical, aliases in interaction_fields:
                if interaction_event.get(canonical) not in (None, ""):
                    continue
                for container in event_containers:
                    value = next(
                        (
                            container.get(alias) for alias in aliases
                            if container.get(alias) not in (None, "")
                        ),
                        None,
                    )
                    if value is not None:
                        interaction_event[canonical] = value
                        break
            interaction_event["type"] = "interaction"
            if not interaction_event.get("threadId") and room_id:
                interaction_event["threadId"] = room_id
            interaction_actor = self._interaction_actor_identity(event)
            if interaction_actor:
                # Hand downstream handlers a canonical, verified actor object.
                interaction_event["user"] = {
                    "uid": interaction_actor["uid"],
                    "nickname": interaction_actor["name"],
                }
            else:
                interaction_event.pop("user", None)
            audit_event(
                "chat.interaction",
                room_id=room_id,
                message_id=interaction_event.get("messageId") or interaction_event.get("message_id"),
                button_id=interaction_event.get("buttonId") or interaction_event.get("button_id"),
                label=interaction_event.get("label"),
                uid=interaction_actor.get("uid") if interaction_actor else None,
                nickname=interaction_actor.get("name") if interaction_actor else None,
                event_id=interaction_event.get("eventId"),
            )
            if await self._handle_social_interaction(room_id, interaction_event):
                return
            await self.voice.handle_interaction(interaction_event)
            return
        if event_type in {"room.end", "room.kicked", "thread.removed"}:
            audit_event("chat.room.ended", room_id=room_id, event_type=event_type)
            self.voice.notify_room_ended(room_id)
            self._forget_room(room_id)
            clear_voice_room(room_id)
            await self.voice.leave_room(room_id, request_leave=False)
            self.voice.search_results.pop(room_id, None)
            social_sessions = getattr(self, "_social_interactions", {})
            for social_key in list(social_sessions):
                if social_key[0] == room_id:
                    social_sessions.pop(social_key, None)
            counter_sessions = getattr(self, "_social_counter_interactions", {})
            for counter_key in list(counter_sessions):
                if counter_key[0] == room_id:
                    counter_sessions.pop(counter_key, None)
            for interaction_key in list(self.voice.interaction_sessions):
                if interaction_key[0] == room_id:
                    self.voice.interaction_sessions.pop(interaction_key, None)
            return
        if event_type in {"room.join", "room.leave", "room.speaker"}:
            participant = event.get("user") or event.get("member") or event.get("author") or {}
            if not isinstance(participant, dict):
                participant = {}
            participant_uid = str(
                participant.get("uid") or participant.get("userId") or participant.get("id") or ""
            )
            self._observe_consciousness(room_id, event_type=event_type, uid=participant_uid)
            audit_event(
                "chat.room.activity",
                room_id=room_id,
                activity=event_type,
                uid=participant.get("uid") or participant.get("userId") or participant.get("id"),
                nickname=participant.get("nickname") or participant.get("displayName"),
            )
            update_voice_room_event(event)
            return
        if event_type in {"message.deleted", "message_delete"}:
            self._observe_consciousness(room_id, event_type="message.deleted")
            audit_event(
                "chat.message.deleted",
                room_id=room_id,
                message_id=event.get("messageId") or event.get("message_id"),
                event_id=event.get("eventId"),
                event_time=event.get("eventTime"),
            )
            return

        if event_type not in {"message", "message.created", "message_create", "message.edited"}:
            return
        message = dict(message_data)
        for source in event_containers:
            for key, value in source.items():
                if _normalized_payload_key(key) in _REPLY_METADATA_KEYS and key not in message:
                    message[key] = value
            for key in ("author", "sender", "user", "member"):
                if key not in message and isinstance(source.get(key), dict):
                    message[key] = source[key]
        uid, raw_name = self._author_raw(message)
        name = safe_display_name(raw_name)
        content = str(message.get("content") or message.get("text") or message.get("body") or "")
        if not content.strip():
            command_payload = next(
                (
                    container.get("command") for container in event_containers
                    if isinstance(container.get("command"), dict)
                ),
                {},
            )
            command_name = str(command_payload.get("name") or "").strip()
            command_args = command_payload.get("args")
            if isinstance(command_args, (list, tuple)):
                command_args = " ".join(str(part) for part in command_args)
            elif not isinstance(command_args, str):
                command_args = ""
            if command_name:
                prefix = str(getattr(self.settings, "command_prefix", "!") or "!")
                content = f"{prefix}{command_name} {command_args}".strip()
                message["content"] = content

        author = next(
            (
                message.get(key) for key in ("author", "sender", "user", "member")
                if isinstance(message.get(key), dict)
            ),
            {},
        )
        audit_event(
            "chat.message.edited" if event_type == "message.edited" else "chat.message.in",
            room_id=room_id,
            room_name=archive_room_name,
            message_id=archive_message_id,
            actor_uid=uid or archive_uid or None,
            actor_name=name or archive_name,
            uid=uid or archive_uid or None,
            nickname=name,
            reply_to_message_id=archive_reply_id,
            author_role=author.get("role"),
            author_level=author.get("level"),
            content=content,
            mentions=message.get("mentions") or [],
            reply_message_id=archive_reply_id,
            trigger=event.get("trigger"),
            command=event.get("command"),
            event_id=event.get("eventId"),
            event_time=archive_event_time,
            edited_time=message.get("editedTime"),
            is_bot=self._is_bot_message(message),
        )
        # Edited messages are logged for visibility but never execute commands again.
        if event_type == "message.edited":
            return
        if not uid or not content.strip() or self._is_bot_message(message):
            return
        direct_call = extract_stella_call(content)
        mentioned = self._is_stella_mentioned(message)
        replied = await self._is_stella_reply_with_lookup(room_id, message, event)
        prefixes = tuple(dict.fromkeys((
            str(self.settings.command_prefix or "!").strip() or "!",
            "!",
            "-",
            "/",
        )))
        # Some Anarchy clients prepend the replied-to user's @label before the
        # command. Strip only a leading user mention and only when a reply target
        # exists; never search arbitrary message text for an executable command.
        command_content = content
        reply_objects = self._reply_reference_objects(message, event)
        has_reply_context = bool(reply_objects) or any(
            source.get(key) for source in (message, event)
            for key in ("replyMessageId", "reply_message_id", "replyToMessageId", "reply_to_message_id")
        )
        if has_reply_context:
            candidate = re.sub(
                r"^(?:(?:<@!?[A-Za-z0-9_-]{1,160}>|@[A-Za-z0-9_.-]{1,64})[\s,;:]+)+(?=[-!/])",
                "",
                command_content,
            ).strip()
            if candidate != command_content:
                command_content = candidate
        # A command prefix in the user's own reply is an explicit invocation,
        # regardless of whether the parent message belongs to Stella or another member.
        prefixed_command = next(
            (item for item in prefixes if command_content.startswith(item) and len(command_content) > len(item)),
            None,
        )
        prefixed_named_call = re.search(
            r"(?<!\w)@?(?:stella|stell|stela)(?!\w)\s*([-!/]\s*.+)$",
            content,
            flags=re.IGNORECASE,
        )
        request_text = (
            prefixed_named_call.group(1).strip()
            if prefixed_named_call
            else direct_call if direct_call is not None
            else command_content
        )
        prefix = next((item for item in prefixes if item and request_text.startswith(item)), None)
        owner_control_request = self._is_owner(uid) and (
            self._is_silence_request(request_text)
            or self._is_resume_request(request_text)
        )
        addressed = (
            direct_call is not None
            or mentioned
            or replied
            or prefixed_command is not None
            or prefixed_named_call is not None
            or owner_control_request
        )
        mention_items = self._mention_payload_items(message.get("mentions"))
        mention_shapes = [f"message.mentions=array:{len(mention_items)}"] if mention_items else []

        structured_targets = (
            self._structured_mention_targets(message, uid) if mention_shapes else []
        )
        if mentioned or structured_targets:
            audit_event(
                "chat.mention.received",
                room_id=room_id,
                event_type=event_type,
                mention_shapes=";".join(mention_shapes[:24]),
                visible_at_count=content.count("@"),
                visible_target_count=0,
                structured_target_count=len(structured_targets),
                stella_uid_match=mentioned,
                stella_text_call=direct_call is not None,
            )
        elif direct_call is not None:
            # A name-based call is a valid activation, but it is not an
            # Anarchy account mention and should not be mislabeled as one.
            audit_event(
                "chat.name_call.received",
                room_id=room_id,
                event_type=event_type,
                stella_text_call=True,
            )

        self._observe_consciousness(
            room_id, event_type="message", uid=uid, content=content,
            addressed=addressed, replied=replied, command=bool(prefix),
        )

        # Global silence suppresses chat replies, automatic replies and voice reading.
        # Only the configured owner can use the explicit wake-up command while muted.
        if await self._global_chat_silenced():
            stop_speech = getattr(self.voice, "stop_all_speech", None)
            if callable(stop_speech):
                await stop_speech()
            if addressed and self._is_owner(uid):
                restore_command = ""
                if prefix:
                    restore_raw = request_text[len(prefix):].strip()
                    restore_command = restore_raw.split(maxsplit=1)[0].casefold() if restore_raw else ""
                if restore_command in {"hablarchat", "despertar"} or (
                    not prefix and self._is_resume_request(request_text)
                ):
                    await self._resume_chat(room_id, uid, name, "", message)
            return

        # Keep the provider's original nickname for exact @label lookup;
        # only its display form is sanitized before it enters chat output.
        self.store.touch_user(uid, raw_name)
        self.store.record_activity(room_id, uid)
        blocked, reason = self._check_antispam(room_id, uid, content, message)
        if blocked:
            if reason:
                warning_id = self.store.add_warning(room_id, uid, name, "stella:auto", "Stella", reason)
                if addressed:
                    await self._reply(room_id, f"⚠️ {name}, detecté actividad repetitiva. Se registró una advertencia #{warning_id}.", message)
            return

        # Sensitive-topic checks run for ordinary room messages, even when
        # Stella was not mentioned. Explicit commands are left to their handlers.
        topic_blocked = False
        if prefix is None:
            topic_blocked = self._consider_sensitive_topic(room_id, uid, name, content, message)
        if topic_blocked:
            return

        remember_match = re.match(
            r"^(?:stella[, ]*)?(?:recuerda(?:me)?|no olvides|ten en cuenta|ten presente|"
            r"guarda en tu memoria|acu[eé]rdate de)\b",
            content.strip(), flags=re.IGNORECASE,
        )
        remembered_facts: list[str] = []
        if remember_match:
            remembered_facts = await self._remember_ai_facts(room_id, uid, content)
        else:
            memory = getattr(self, "ai_memory", None)
            extract = getattr(memory, "extract_explicit_facts", None)
            if callable(extract) and extract(content):
                self._schedule_background(
                    self._remember_ai_facts(room_id, uid, content), label="fact-capture"
                )
        vector_memory = getattr(self, "vector_memory", None)
        if addressed and vector_memory is not None and self.store.get_setting(room_id, f'vector_memory_enabled:{uid}', '0') == '1':
            self._schedule_background(
                vector_memory.index_message(room_id, uid, name, content), label="vector-index"
            )

        if prefix:
            command_handled = await self._command(
                room_id, uid, name, request_text[len(prefix):].strip(), message
            )
            # Only a registered command or a high-confidence typo consumes
            # the prefixed message. Emotes such as "-darle papitas-" and
            # "/tomar su taza..." stay ordinary chat, not command errors.
            if command_handled is not False:
                return
            prefix = None
            # A message that merely starts with a punctuation character is
            # ordinary chat when no command matches; it still goes through
            # the room's preventive topic filter before we return silently.
            topic_blocked = self._consider_sensitive_topic(room_id, uid, name, content, message)
            if topic_blocked:
                return
            explicitly_addressed = bool(
                direct_call is not None or mentioned or replied
                or prefixed_named_call is not None or owner_control_request
            )
            if not explicitly_addressed:
                return
            request_text = (
                direct_call if direct_call is not None
                else prefixed_named_call.group(1).strip()
                if prefixed_named_call else command_content
            )
            addressed = True

        if not addressed:
            # Stella never initiates or joins ordinary room conversations.
            return

        if self._is_silence_request(request_text):
            if self._is_owner(uid):
                await self._silence_chat(room_id, uid, name, "", message)
            else:
                _audit_admin_operation("global_silence", room_id, False)
            return
        # A direct call containing only Stella's name (possibly with
        # punctuation or a short greeting) is a presence check, never an AI query.
        normalized_call = re.sub(r"[\s,;:!?¡¿.]+", "", request_text).casefold()
        if not normalized_call or normalized_call in {"hola", "holi", "hey", "ey", "oye", "buenas", "buenosdias", "buenastardes", "buenasnoches"}:
            await self._reply(room_id, "¡Aquí estoy! ¿Qué necesitas?", message)
            return

        normalized_request = re.sub(
            r"[^a-z0-9]+",
            " ",
            unicodedata.normalize("NFKD", request_text).casefold(),
        ).strip()
        if re.match(
            r"^(?:recuerda(?:me)?|no olvides|ten en cuenta|ten presente|"
            r"guarda en tu memoria|acu[eé]rdate de)\b",
            request_text,
            flags=re.IGNORECASE,
        ):
            await self._reply(
                room_id,
                "He guardado ese dato en tus recuerdos de esta sala."
                if remembered_facts else
                "No pude guardar ese dato. Comprueba que la memoria esté activada y que no contenga información sensible o credenciales.",
                message,
            )
            return
        if normalized_request in {"ayuda", "help"}:
            await self._reply(room_id, "Claro. ¿Con qué necesitas ayuda?", message)
            return

        playful_tone = classify_playful_stella_message(
            request_text,
            explicitly_addressed=bool(direct_call is not None or mentioned or replied),
        )
        if playful_tone:
            # Detection remains local and deterministic; Gemini/Groq generate the
            # contextual comeback. The local repertoire is only an outage fallback.
            self._schedule_ai_assist(
                room_id, uid, name, request_text, message, playful_tone
            )
            return
        affection = detect_affectionate_expression(request_text)
        if affection:
            replies = {
                "love": "Qué bonito detalle. Gracias por decírmelo; me alegra acompañarte.",
                "care": "Gracias. Aprecio que te preocupes.",
                "gratitude": "De nada. Me alegra haber podido ayudarte.",
                "compliment": "Muchas gracias por el cumplido. Qué amable.",
                "greeting": "¡Hola! ¿En qué puedo ayudarte?",
                "miss_you": "Me alegra que hayas vuelto. ¿Qué hacemos hoy?",
            }
            await self._reply(room_id, replies.get(affection, "Gracias por tu mensaje."), message)
            return
        if await self._check_auto_replies(room_id, request_text, message):
            return
        natural = interpret_natural_request("Stella " + request_text)
        if natural and not natural.startswith("asistente "):
            await self._command(room_id, uid, name, natural, message)
        else:
            prompt = natural.removeprefix("asistente ").strip() if natural else request_text
            self._schedule_ai_assist(room_id, uid, name, prompt, message)

    def _stella_identity_ids(self) -> set[str]:
        platform = getattr(self, "platform", None)
        identity = getattr(platform, "identity", {}) or {}
        if not isinstance(identity, dict):
            return set()
        return {str(identity.get(k) or "").strip() for k in ("uid", "userId", "id", "botId", "bot_id") if str(identity.get(k) or "").strip()}

    def _is_stella_mentioned(self, message: dict[str, Any]) -> bool:
        # Activation by account mention requires Anarchy's structured UID.
        # Plain text such as "@Stella" is handled only by the separate
        # conversational name-call detector, not the recipient resolver.
        return mention_system.identity_mentioned(
            message,
            "",
            self._stella_identity_ids(),
            set(),
        )
    @staticmethod
    def _reply_reference_objects(*sources: dict[str, Any]) -> list[dict[str, Any]]:
        return mention_system.reply_reference_objects(*sources)
    def _is_stella_reply(self, room_id: str, message: dict[str, Any], event: dict[str, Any] | None = None) -> bool:
        sources = (message, event or {})
        ids = set()
        for source in sources:
            for key in ("replyMessageId", "reply_message_id", "replyToMessageId", "reply_to_message_id", "referencedMessageId", "referenced_message_id", "quotedMessageId", "quoted_message_id"):
                value = source.get(key)
                if isinstance(value, (str, int)) and str(value).strip():
                    ids.add(str(value).strip())
        objects = self._reply_reference_objects(*sources)
        for item in objects:
            for key in ("messageId", "message_id", "id"):
                value = item.get(key)
                if isinstance(value, (str, int)) and str(value).strip():
                    ids.add(str(value).strip())
        has_sent = getattr(self.platform, "has_sent_message", None)
        if callable(has_sent) and any(has_sent(room_id, item_id) for item_id in ids):
            return True
        expected = self._stella_identity_ids()
        for item in objects:
            author = item.get("author") or item.get("sender") or item.get("user")
            if isinstance(author, dict):
                author_ids = {str(author.get(k) or "").strip() for k in ("uid", "userId", "user_id", "userID", "userUid", "authorUid", "authorId", "senderUid", "senderId", "actorUid", "actorId", "id", "botId", "bot_id") if str(author.get(k) or "").strip()}
                if author_ids & expected:
                    return True
        return False
    async def _is_stella_reply_with_lookup(
        self, room_id: str, message: dict[str, Any], event: dict[str, Any] | None = None
    ) -> bool:
        """Confirm a reply to Stella even after the local sent-ID cache is empty."""
        # Explicit commands resolve quoted authors in their own dispatcher;
        # skip the extra conversational lookup for these command messages.
        content = str(message.get("content") or message.get("text") or "").strip()
        prefixes = tuple(dict.fromkeys((
            str(getattr(self.settings, "command_prefix", "!") or "!").strip() or "!",
            "!", "-", "/",
        )))
        if any(content.startswith(prefix) and len(content) > len(prefix) for prefix in prefixes):
            return False
        if re.match(r"^\s*(?:oye\s+)?@?stella\b\s*[!/-]\s*\w+", content, re.IGNORECASE):
            return False
        if self._is_stella_reply(room_id, message, event):
            return True
        sources = (message, event or {})
        objects = self._reply_reference_objects(*sources)
        expected = self._stella_identity_ids()
        # If the reply already carries the original message author, its UID is
        # authoritative; do not issue a second API read for social commands.
        for item in objects:
            author = item.get("author") or item.get("sender") or item.get("user")
            if not isinstance(author, dict):
                continue
            author_ids = {
                str(author.get(key) or "").strip()
                for key in ("uid", "userId", "user_id", "userID", "userUid", "authorUid", "authorId", "senderUid", "senderId", "actorUid", "actorId", "id", "botId", "bot_id")
                if str(author.get(key) or "").strip()
            }
            if author_ids & expected:
                return True
            if author_ids:
                return False
        # Reply detection is event-local too. A message ID alone cannot
        # identify its author, and Stella must not read the parent via Anarchy.
        return False

    @staticmethod
    def _is_bot_message(message: dict[str, Any]) -> bool:
        author = next(
            (
                message.get(key) for key in ("author", "sender", "user", "member")
                if isinstance(message.get(key), dict)
            ),
            {},
        )
        return bool(author.get("isBot") or author.get("is_bot") or author.get("bot"))

    def _forget_room(self, room_id: str) -> None:
        ai_queues = getattr(self, "_ai_session_queues", {})
        for key, state in list(ai_queues.items()):
            if isinstance(key, tuple) and key and key[0] == str(room_id):
                ai_queues.pop(key, None)
                for task in tuple(state.get("tasks", ())):
                    if isinstance(task, asyncio.Task) and not task.done():
                        task.cancel()
        reply_cache = getattr(self, "_reply_author_cache", {})
        for key in list(reply_cache):
            if key[0] == str(room_id):
                reply_cache.pop(key, None)
        for session_key in list(self.ai._memory):
            if session_key.startswith(str(room_id) + ":"):
                self.ai.forget_session(session_key)
        for session_key in list(self.ai_core._memory):
            if session_key.startswith(str(room_id) + ":"):
                self.ai_core._memory.pop(session_key, None)
        getattr(self, "_social_room_activity", {}).pop(str(room_id), None)
        cooldowns = getattr(self, "_sensitive_topic_warning_cooldown", {})
        for key in list(cooldowns):
            if isinstance(key, tuple) and key[0] == str(room_id):
                cooldowns.pop(key, None)
        getattr(self, "_sensitive_topic_filter_settings_cache", {}).pop(str(room_id), None)
        for mapping in (self._recent, self._warned_until, self._auto_reply_cooldown):
            for key in list(mapping):
                if key[0] == room_id:
                    mapping.pop(key, None)

    def _sensitive_topic_filters_enabled(self, room_id: str) -> bool:
        """Read the room toggle with a short cache to avoid per-message DB work."""
        key = str(room_id or "").strip()
        if not key:
            return False
        now = time.monotonic()
        cache = getattr(self, "_sensitive_topic_filter_settings_cache", None)
        if not isinstance(cache, dict):
            cache = {}
            self._sensitive_topic_filter_settings_cache = cache
        cached = cache.get(key)
        if cached and cached[0] > now:
            return bool(cached[1])
        try:
            enabled = str(
                self.store.get_setting(key, "sensitive_topic_filters_enabled", "1")
            ).strip().casefold() not in {"0", "false", "off", "no", "desactivado"}
        except Exception as exc:
            # A settings-store outage must not make Stella interrupt the room.
            log.warning("Sensitive-topic filter setting unavailable (%s).", type(exc).__name__)
            return False
        cache[key] = (now + 15.0, enabled)
        if len(cache) > 1000:
            for old_key, (expires, _) in list(cache.items()):
                if expires <= now:
                    cache.pop(old_key, None)
            while len(cache) > 1000:
                cache.pop(next(iter(cache)))
        return enabled

    def _consider_sensitive_topic(
        self,
        room_id: str,
        uid: str,
        name: str,
        content: str,
        message: dict[str, Any],
    ) -> bool:
        """Warn only for clear violations and consume them to avoid a second reply."""
        room_key = str(room_id or "").strip()
        if not room_key or not self._sensitive_topic_filters_enabled(room_key):
            return False

        signal = inspect_sensitive_message(content)
        if signal is None:
            return False

        now = time.monotonic()
        cooldowns = getattr(self, "_sensitive_topic_warning_cooldown", None)
        if not isinstance(cooldowns, dict):
            cooldowns = {}
            self._sensitive_topic_warning_cooldown = cooldowns

        # Rate-limit repeated notices per room/category. The triggering message
        # is still consumed during cooldown, so Stella does not answer it twice.
        cooldown_key = (room_key, signal.category)
        for key, expiry in list(cooldowns.items()):
            if float(expiry or 0.0) <= now:
                cooldowns.pop(key, None)
        if float(cooldowns.get(cooldown_key, 0.0) or 0.0) > now:
            return True

        if len(cooldowns) >= 2000:
            cooldowns.clear()
        cooldowns[cooldown_key] = now + 15.0

        warning = (
            "Advertencia: este mensaje infringe las normas de convivencia. "
            "No continúen con amenazas, ataques discriminatorios ni solicitudes "
            "de contenido sexual explícito."
        )
        audit_event(
            "chat.topic_filter.warning",
            room_id=room_key,
            category=signal.category,
            level=signal.level,
        )
        self._schedule_background(
            self._reply(room_key, warning, dict(message)),
            label="topic-filter-warning",
        )
        return True

    def _antispam_config(self, room_id: str) -> dict[str, int | bool]:
        defaults = {
            "antispam_enabled": "1", "antispam_max_messages": "7",
            "antispam_window_seconds": "8", "antispam_repeat_limit": "3",
            "antispam_max_links": "4", "antispam_max_mentions": "8",
        }
        values = {key: self.store.get_setting(room_id, key, default) for key, default in defaults.items()}
        def bounded(key: str, default: int, low: int, high: int) -> int:
            try:
                return max(low, min(high, int(values[key])))
            except (TypeError, ValueError):
                return default
        return {
            "enabled": values["antispam_enabled"] == "1",
            "max_messages": bounded("antispam_max_messages", 7, 3, 20),
            "window_seconds": bounded("antispam_window_seconds", 8, 3, 60),
            "repeat_limit": bounded("antispam_repeat_limit", 3, 2, 10),
            "max_links": bounded("antispam_max_links", 4, 2, 12),
            "max_mentions": bounded("antispam_max_mentions", 8, 3, 20),
        }

    def _check_antispam(self, room_id: str, uid: str, content: str, message: dict[str, Any] | None = None) -> tuple[bool, str | None]:
        if self._is_admin(uid):
            return False, None
        config = self._antispam_config(room_id)
        if not config["enabled"]:
            return False, None
        now = time.monotonic()
        # Per-message work stays O(1): only the current member's queue uses its
        # exact configured window. Global memory housekeeping runs at most once
        # every 15 seconds and uses the maximum supported 60-second window,
        # avoiding thousands of SQLite setting reads during a busy chat.
        last_prune = float(getattr(self, "_last_antispam_prune", 0.0) or 0.0)
        if now - last_prune >= 15.0:
            self._last_antispam_prune = now
            stale_before = now - 60.0
            for tracked, tracked_queue in list(self._recent.items()):
                while tracked_queue and tracked_queue[0][0] < stale_before:
                    tracked_queue.popleft()
                if not tracked_queue:
                    self._recent.pop(tracked, None)
                    self._warned_until.pop(tracked, None)
            for tracked, expiry in list(self._warned_until.items()):
                if expiry <= now:
                    self._warned_until.pop(tracked, None)
            for tracked, expiry in list(self._auto_reply_cooldown.items()):
                if expiry <= now:
                    self._auto_reply_cooldown.pop(tracked, None)
        key = (room_id, uid)
        if key not in self._recent and len(self._recent) >= MAX_TRACKED_USERS:
            oldest = min(self._recent, key=lambda item: self._recent[item][0][0] if self._recent[item] else now)
            self._recent.pop(oldest, None)
            self._warned_until.pop(oldest, None)
        queue = self._recent[key]
        digest = hashlib.sha256(content.casefold().encode("utf-8")).hexdigest()
        window = int(config["window_seconds"])
        while queue and now - queue[0][0] > window:
            queue.popleft()
        queue.append((now, digest))
        repeats = sum(1 for _, item in queue if item == digest)
        links = len(re.findall(r"(?:https?://|www\.)\S+", content, flags=re.I))
        mentions = (message or {}).get("mentions") or []
        mention_count = len(mentions) if isinstance(mentions, list) else 0
        reason = ""
        if links > int(config["max_links"]):
            reason = f"Exceso de enlaces en un mensaje ({links})."
        elif mention_count > int(config["max_mentions"]):
            reason = f"Menciones masivas en un mensaje ({mention_count})."
        elif len(queue) >= int(config["max_messages"]) or repeats >= int(config["repeat_limit"]):
            reason = "Antispam automático: demasiados mensajes o contenido repetido."
        if reason:
            if self._warned_until.get(key, 0) <= now:
                self._warned_until[key] = now + ANTISPAM_WARNING_COOLDOWN
                queue.clear()
                return True, reason
            return True, None
        return False, None

    async def _check_auto_replies(self, room_id: str, content: str, message: dict[str, Any]) -> bool:
        if self.store.get_setting(room_id, "auto_replies_enabled", "1") != "1":
            return False
        normalized = " ".join(content.casefold().split())
        now = time.monotonic()
        for rule in self.store.auto_reply_rules(room_id):
            trigger = " ".join(str(rule["trigger_text"]).casefold().split())
            if trigger and normalized == trigger:
                key = (room_id, int(rule["id"]))
                if len(self._auto_reply_cooldown) >= 3000:
                    self._auto_reply_cooldown = {existing: expiry for existing, expiry in self._auto_reply_cooldown.items() if expiry > now}
                if self._auto_reply_cooldown.get(key, 0) > now:
                    continue
                self._auto_reply_cooldown[key] = now + 15
                await self._reply(room_id, str(rule["response_text"]), message)
                return True
        return False

    async def _command(
        self, room_id: str, uid: str, name: str, raw: str, message: dict[str, Any]
    ) -> bool:
        if not raw:
            return
        parts = raw.split(maxsplit=1)
        # Normalize the command token independently from its arguments. This
        # accepts harmless trailing punctuation such as /pasear. without
        # interpreting punctuation elsewhere in the message as a command.
        command = normalize_command_name(parts[0])
        # Discard client-supplied internal resolution metadata. The trusted
        # result is rebuilt from this signed Anarchy event below.
        message.pop("_stella_recipient_resolution", None)
        # Keep the original Anarchy event intact for recipient resolution when
        # normalized command args omit a native mention annotation.
        message.setdefault(
            "_stella_original_content",
            str(message.get("content") or message.get("text") or message.get("body") or ""),
        )
        message["_stella_command"] = command
        args = parts[1].strip() if len(parts) > 1 else ""
        # Resolve only the command's explicit arguments, not an @Stella prefix
        # used to address the bot before the command token.
        message["_stella_recipient_text"] = args
        # Accept the spaced spelling users naturally type as well.
        if command == "regalar" and args.casefold().startswith("puntos"):
            remainder = args[6:]
            if not remainder or remainder[0].isspace():
                command = "regalarpuntos"
                args = remainder.strip()
        message["_stella_command"] = command

        # Restrict the complete economy command family to every room except 191.
        # This runs before reply-target resolution or any balance/store operation.
        if economy_command_blocked(room_id, command):
            await self._reply(room_id, "La economía está desactivada en esta sala.", message)
            return True

        routes = {
            "ayuda": self._help_command, "help": self._help_command, "comandos": self._help_command, "menu": self._help_command,
            "amistad": self._affinity, "daily": self._daily, "calc": self._calculate,
            "investiga": self._research, "investigacion": self._research, "investigación": self._research,
            "media": self._multimedia, "mi_uid": self._uid, "matematica": self._calculate,
            "matemática": self._calculate, "reputacion": self._affinity, "reputación": self._affinity,
            "texto": self._analyze_text, "top": self._ranking, "transferir": self._pay,
            "volume": self._music_volume, "continuar": self._ai,
            "ping": self._ping, "miuid": self._uid, "uid": self._uid,
            "idbot": self._bot_id, "botid": self._bot_id, "identidadbot": self._bot_id,
            "azar": self._random, "frase": self._quote,
            "estado": self._status, "status": self._status,
            "advertir": self._warn, "warn": self._warn,
            "advertencias": self._warnings, "warnings": self._warnings,
            "quitaradvertencia": self._unwarn, "unwarn": self._unwarn,
            "antispam": self._antispam,
            "filtros": self._topic_filters,
            "encuesta": self._poll, "poll": self._poll,
            "evento": self._event, "eventos": self._event, "event": self._event,
            "actividad": self._activity,
            "notificaciones": self._notifications, "avisos": self._notifications,
            "respuesta": self._auto_reply, "respuestas": self._auto_reply,
            "traducir": self._translate, "translate": self._translate,
            "ia": self._ai, "asistente": self._ai, "memoria": self._vector_memory_command,
            "historial": self._room_history_command,
            "presencia": self._stella_presence, "proactiva": self._stella_presence,
            "consciencia": self._consciousness_status,
            "investigar": self._research, "investigate": self._research,
            "analizar": self._inspect,
            "analizartexto": self._analyze_text, "analizatexto": self._analyze_text,
            "ortografia": self._spelling,
            "calcular": self._calculate,
            "fecha": self._date_time, "zona": self._date_time,
            "perfil": self._profile, "bio": self._bio, "miestado": self._my_status,
            "tienda": self._shop, "titulo": self._custom_title, "titulopersonalizado": self._custom_title,
            "auditarconomia": self._economy_audit,
            "puntos": self._points, "saldo": self._points, "ranking": self._ranking, "banco": self._bank,
            "movimientos": self._movements, "economia": self._economy_admin,
            "regalarpuntos": self._give_points, "darpuntos": self._give_points,
            "darmepuntos": self._give_self_points, "quitarpuntos": self._remove_points,
            "quitarbanco": self._remove_bank_points,
            "ruleta": self._roulette, "apostar": self._bet_challenge,
            "aceptarapuesta": self._accept_bet, "rechazarapuesta": self._reject_bet,
            "misapuestas": self._bet_history,
            "diario": self._daily, "trabajar": self._work, "pagar": self._pay,
            "regalo": self._gift, "muro": self._wall, "afinidad": self._affinity,
            "duelo": self._duel,
            "playlist": self._playlist,
            "multimedia": self._multimedia, "imagen": self._image_search,
            "video": self._video_search, "audio": self._audio_search,
            "admin": self._admin_panel, "centro": self._admin_panel,
            "fuentes": self._sources, "saludfuentes": self._sources, "metricas": self._metrics,
            "autotest": self._autotest, "laboratorio": self._autotest,
            "sistema": self._status, "diagnostico": self._status,
            "rendimiento": self._metrics, "nexus": self._admin_panel, "paneladmin": self._admin_panel,
            "perfilbot": self._bot_profile, "avatarbot": self._bot_avatar,
            "silenciarchat": self._silence_chat,
            "hablarchat": self._resume_chat, "despertar": self._resume_chat,
            "mencionar": self._mention_users, "mention": self._mention_users,
            "volumen": self._music_volume, "subirvolumen": self._music_volume_up,
            "bajarvolumen": self._music_volume_down, "silencio": self._music_mute,
            "volumenlectura": self._tts_volume, "subirvolumenlectura": self._tts_volume_up,
            "bajarvolumenlectura": self._tts_volume_down, "silenciolectura": self._tts_mute,
            "salas": self._rooms,
            "interaccion": self._interaction_help,
            "roast": self._roast, "ship": self._ship,
            "trivia": self._trivia, "responder": self._trivia_answer,
            "adivina": self._guess, "intento": self._guess_attempt,
            "verdad": self._truth, "8ball": self._eight_ball,
            "elige": self._choose, "chiste": self._joke, "reto": self._challenge,
            "join": self._voice_command, "salirsala": self._voice_command,
            "leer": self._voice_command, "noleer": self._voice_command,
            "voz": self._voice_command, "tts": self._voice_command,
            "dj": self._voice_command, "reproducir": self._voice_command,
            "pausa": self._voice_command, "pausar": self._voice_command,
            "reanudar": self._voice_command,
            "saltar": self._voice_command, "cola": self._voice_command,
            "djdetener": self._voice_command, "djstop": self._voice_command,
            "saludfuentes": self._sources,
            "eliminarmensajes": self._delete_own_messages,
        }
        social_actions = set(SOCIAL_ACTION_COMMANDS)
        # All recipient-bearing commands use one UID resolver: native mentions
        # first, then the author of the replied-to message when no UID was supplied.
        target_commands = social_actions | {
            "roast", "afinidad", "amistad", "reputacion", "duelo", "ship",
            "pagar", "transferir", "regalo", "regalarpuntos", "darpuntos",
            "quitarbanco", "quitarpuntos", "apostar", "advertir",
            "mencionar", "mention", "perfil", "warnings", "advertencias",
        }
        message["_stella_sender_uid"] = str(uid or "").strip()
        message["_stella_room_id"] = str(room_id or "").strip()
        reply_context = bool(
            mention_system.reply_reference_objects(message)
            or mention_system.reply_message_ids(message)
            or any(
                _normalized_payload_key(key) in _REPLY_METADATA_KEYS
                for key in message
            )
        )
        message.pop("_stella_reply_target", None)
        message.pop("_stella_reply_target_unresolved", None)
        native_recipient_uids = self._structured_mention_targets(message, uid)
        explicit_recipient_labels = self._recipient_mention_labels(message)
        native_mention_payload_present = self._has_other_user_mention_payload(message, uid)
        if (
            command in target_commands
            and reply_context
            and not native_recipient_uids
            and not explicit_recipient_labels
            and not native_mention_payload_present
        ):
            message["_stella_resolving_command"] = command
            try:
                reply_target = await self._resolve_reply_target(room_id, message, uid)
            finally:
                message.pop("_stella_resolving_command", None)
            if reply_target:
                message["_stella_reply_target"] = reply_target
            else:
                message["_stella_reply_target_unresolved"] = True
        if command in target_commands:
            self._command_recipients(message, uid)
        if command in social_actions:
            message["_stella_social_action"] = SOCIAL_ACTION_COMMANDS.get(command, command)
            await self._social_action(room_id, uid, name, args, message)
            return True
        handler = routes.get(command)
        if command in _PRIVATE_ADMIN_COMMANDS:
            authorized = self._is_admin(uid)
            _audit_admin_operation(command, room_id, authorized)
            # Admin commands must remain usable by their authorized operator.
            # Anarchy has no private bot-DM endpoint, so authorized results are
            # returned in the invoking room; unauthorized attempts stay silent.
            if not authorized:
                message["_stella_admin_silent"] = True
        if handler is None:
            suggestion = suggest_command(command, set(routes) | social_actions)
            if suggestion:
                prefix = self.settings.command_prefix
                await self._reply(room_id, f"No reconozco {prefix}{command}. ¿Quisiste decir {prefix}{suggestion[0]}? No ejecutaré la sugerencia automáticamente.", message)
                return True
            # A leading !, - or / is not enough to turn roleplay or ordinary
            # text into a command. Unknown, low-confidence tokens are ignored.
            # Only an explicit, high-confidence typo gets a suggestion.
            return False
        message["_stella_command"] = command
        await handler(room_id, uid, name, args, message)
        return True

    async def _calculate(self, room_id, uid, name, args, message):
        try:
            result = format_calculation_result(calculate_expression(args))
        except ValueError as exc:
            await self._reply(room_id, f"Uso: {self.settings.command_prefix}calcular <operación>\n{exc}", message)
            return
        await self._reply(room_id, f"🧮 {args[:160]} = {result}", message)

    async def _translate(self, room_id, uid, name, args, message):
        language, separator, content = args.partition("|")
        language = language.strip()
        content = content.strip()
        if not separator or not language or not content:
            prefix = getattr(getattr(self, "settings", None), "command_prefix", "!")
            await self._reply(room_id, f"Uso: {prefix}traducir <idioma> | <texto>", message)
            return
        if len(content) > 2500:
            await self._reply(room_id, "El texto para traducir no puede superar 2500 caracteres.", message)
            return
        try:
            translated = await self.ai_core.translate(
                language,
                content,
                self.services.ai_request,
                rate_key=uid,
            )
        except Exception:
            log.exception("Translation command failed")
            await self._reply(room_id, "No pude completar la traducción. Revisa el proveedor de IA o inténtalo más tarde.", message)
            return
        await self._reply(room_id, translated, message)

    async def _date_time(self, room_id, uid, name, args, message):
        zone = args.strip() if str(message.get("_stella_command") or "") == "zona" else "America/Santiago"
        try:
            result = datetime_text(zone)
        except ValueError as exc:
            await self._reply(room_id, str(exc), message)
            return
        await self._reply(room_id, result, message)

    async def _analyze_text(self, room_id, uid, name, args, message):
        mode, separator, content = args.partition(" ")
        mode = mode.casefold().strip()
        allowed = {"resumir", "corregir", "reescribir", "extraer", "contradicciones"}
        if not separator or mode not in allowed or not content.strip():
            await self._reply(room_id, "Uso: !analizartexto resumir|corregir|reescribir|extraer|contradicciones <texto>", message)
            return
        instructions = {
            "resumir": "Resume el texto conservando sus ideas esenciales y sin añadir datos.",
            "corregir": "Corrige ortografía, gramática y concordancia. Conserva el significado y el estilo.",
            "reescribir": "Reescribe el texto con mayor claridad y naturalidad, sin cambiar la información.",
            "extraer": "Extrae los datos, nombres, fechas y puntos importantes que aparezcan explícitamente.",
            "contradicciones": "Identifica contradicciones internas. Distingue contradicciones reales de datos que simplemente no se relacionan.",
        }[mode]
        answer = await self.ai_core.task_response(
            "text_analysis", content[:5500], self.services.ai_request,
            extra_instructions=instructions[mode] if isinstance(instructions, dict) else instructions,
            rate_key=uid,
        )
        await self._reply(room_id, answer, message)

    def _remember_reply_author(
        self, room_id: str, message_id: str, author_uid: str, author_name: str
    ) -> None:
        """Keep a short-lived, content-free author index for recent webhook messages."""
        room = str(room_id or "").strip()
        reference = str(message_id or "").strip()
        uid = str(author_uid or "").strip()
        if not room or not reference or not uid or len(reference) > 160 or len(uid) > 160:
            return
        cache = getattr(self, "_reply_author_cache", None)
        if not isinstance(cache, OrderedDict):
            cache = OrderedDict()
            self._reply_author_cache = cache
        now = time.monotonic()
        while cache:
            oldest_key = next(iter(cache))
            oldest_value = cache[oldest_key]
            if (
                not isinstance(oldest_value, tuple) or not oldest_value
                or now - float(oldest_value[0]) > _REPLY_AUTHOR_CACHE_TTL_SECONDS
            ):
                cache.popitem(last=False)
            else:
                break
        safe_name = safe_display_name(author_name or "usuario")
        # SQLite is the longer-lived local index. It contains no message body,
        # and it is deliberately separate from Qdrant, embeddings and AI memory.
        persist_author = getattr(getattr(self, "store", None), "remember_message_author", None)
        if callable(persist_author):
            try:
                persist_author(room, reference, uid, safe_name)
            except Exception as exc:
                log.warning(
                    "Local reply-author index write failed (%s).",
                    type(exc).__name__,
                )
        cache[(room, reference)] = (now, uid, safe_name)
        cache.move_to_end((room, reference))
        while len(cache) > _REPLY_AUTHOR_CACHE_MAX_ENTRIES:
            cache.popitem(last=False)

    def _cached_reply_author(
        self, room_id: str, message_ids: list[str], excluded_uids: set[str]
    ) -> dict[str, str] | None:
        """Resolve only exact recent message IDs captured from signed webhooks."""
        cache = getattr(self, "_reply_author_cache", None)
        if not isinstance(cache, OrderedDict) or not cache:
            return None
        now = time.monotonic()
        while cache:
            oldest_key = next(iter(cache))
            oldest_value = cache[oldest_key]
            if (
                not isinstance(oldest_value, tuple) or not oldest_value
                or now - float(oldest_value[0]) > _REPLY_AUTHOR_CACHE_TTL_SECONDS
            ):
                cache.popitem(last=False)
            else:
                break
        room = str(room_id or "").strip()
        for message_id in message_ids:
            reference = str(message_id or "").strip()
            entry = cache.get((room, reference)) if reference else None
            if not entry:
                continue
            _, uid, name = entry
            if uid and uid not in excluded_uids:
                cache[(room, reference)] = (now, uid, name)
                cache.move_to_end((room, reference))
                return {"uid": uid, "name": safe_display_name(name)}
        return None

    async def _resolve_reply_target(
        self, room_id: str, message: dict[str, Any], sender_uid: str
    ) -> dict[str, str] | None:
        """Read the quoted author's UID only from Anarchy webhook/API data."""
        sender = str(sender_uid or "").strip()
        excluded = {sender} | self._stella_identity_ids()
        reply_ids = mention_system.reply_message_ids(message)
        has_reference = bool(
            mention_system.reply_reference_objects(message)
            or reply_ids
            or any(
                _normalized_payload_key(key) in _REPLY_METADATA_KEYS
                for key in message
            )
        )
        command = str(
            message.get("_stella_resolving_command")
            or message.get("_stella_command")
            or "command"
        )[:48]

        embedded = mention_system.author_from_reply_objects(message)
        if embedded and embedded["uid"] not in excluded:
            audit_event(
                "chat.reply_target.resolution",
                room_id=str(room_id),
                command=command,
                outcome="resolved",
                source="webhook_reply_author",
                lookup_attempted=False,
                sender_uid=sender or None,
                target_uid=embedded["uid"],
                target_uid_available=True,
                embedded_author_present=True,
                resolved_target_uid=embedded["uid"],
                reply_message_reference=reply_ids[0] if reply_ids else None,
                message_reference=str(
                    message.get("messageId") or message.get("message_id")
                    or message.get("id") or ""
                )[:160] or None,
            )
            return embedded

        # Prefer the exact UID captured when the original webhook arrived.
        # Sticker/attachment messages can be present in the chat and still be
        # unavailable through Anarchy's message-read endpoint (404).
        cached = self._cached_reply_author(str(room_id), reply_ids, excluded)
        if cached:
            audit_event(
                "chat.reply_target.resolution",
                room_id=str(room_id),
                command=command,
                outcome="resolved",
                source="recent_webhook_message_cache",
                lookup_attempted=False,
                api_lookup_attempted=False,
                sender_uid=sender or None,
                target_uid=cached["uid"],
                target_uid_available=True,
                embedded_author_present=False,
                resolved_target_uid=cached["uid"],
                reply_message_reference=reply_ids[0] if reply_ids else None,
                message_reference=str(
                    message.get("messageId") or message.get("message_id")
                    or message.get("id") or ""
                )[:160] or None,
            )
            return cached

        # Recover authorship from an exact signed-webhook record persisted in
        # Stella's own SQLite database. This survives the in-memory TTL and does
        # not consult Qdrant, embeddings, nicknames, or an AI provider.
        find_local_author = getattr(
            getattr(self, "store", None), "find_message_author", None
        )
        if has_reference and reply_ids and callable(find_local_author):
            try:
                local_record = find_local_author(str(room_id), reply_ids)
            except Exception as exc:
                local_record = None
                log.warning(
                    "Local reply-author index lookup failed (%s).",
                    type(exc).__name__,
                )
            if isinstance(local_record, dict):
                local_target = mention_system.identity_from_object(
                    {
                        "uid": local_record.get("uid"),
                        "nickname": local_record.get("name"),
                    },
                    allow_generic_id=False,
                )
                if local_target:
                    if local_target["uid"] not in excluded:
                        audit_event(
                            "chat.reply_target.resolution",
                            room_id=str(room_id),
                            command=command,
                            outcome="resolved",
                            source="local_sqlite_message_index",
                            lookup_attempted=False,
                            api_lookup_attempted=False,
                            sender_uid=sender or None,
                            target_uid=local_target["uid"],
                            target_uid_available=True,
                            embedded_author_present=bool(embedded),
                            resolved_target_uid=local_target["uid"],
                            reply_message_reference=reply_ids[0],
                            message_reference=str(
                                message.get("messageId") or message.get("message_id")
                                or message.get("id") or ""
                            )[:160] or None,
                        )
                        return local_target
                    # The exact webhook record confirms that the quoted author
                    # is the sender or Stella. Never replace that identity using
                    # another source.
                    audit_event(
                        "chat.reply_target.resolution",
                        room_id=str(room_id),
                        command=command,
                        outcome="unresolved",
                        source="quoted_author_excluded",
                        lookup_attempted=False,
                        api_lookup_attempted=False,
                        sender_uid=sender or None,
                        target_uid=None,
                        target_uid_available=False,
                        embedded_author_present=bool(embedded),
                        reply_message_reference=reply_ids[0],
                        message_reference=str(
                            message.get("messageId") or message.get("message_id")
                            or message.get("id") or ""
                        )[:160] or None,
                    )
                    return None

        # Anarchy's exact message-read endpoint remains the last fallback for
        # replies whose author is absent from both the webhook and local index.
        api_lookup_attempted = False
        api_lookup_outcome: str | None = None
        api_author_confirmed = False
        get_message_result = getattr(self.platform, "get_message_result", None)
        if has_reference and callable(get_message_result):
            for reply_id in reply_ids[:2]:
                if not reply_id.isdigit():
                    continue
                api_lookup_attempted = True
                try:
                    api_result = await asyncio.wait_for(
                        get_message_result(str(room_id), reply_id),
                        timeout=3.0,
                    )
                except asyncio.TimeoutError:
                    api_lookup_outcome = "timeout"
                    log.warning("Reply author Anarchy API lookup timed out.")
                    break
                except Exception as exc:
                    api_lookup_outcome = "exception"
                    log.warning(
                        "Reply author Anarchy API lookup failed (%s).",
                        type(exc).__name__,
                    )
                    break

                if not isinstance(api_result, dict):
                    api_lookup_outcome = "unexpected_result"
                    continue
                api_lookup_outcome = str(api_result.get("reason") or "unknown")[:48]
                record = api_result.get("message")
                target = mention_system.author_from_message_record(record)
                if target:
                    # A confirmed author is authoritative, including when the
                    # author is the command sender or Stella. Never override
                    # that fact with a stale archive record.
                    api_author_confirmed = True
                    if target["uid"] not in excluded:
                        audit_event(
                            "chat.reply_target.resolution",
                            room_id=str(room_id),
                            command=command,
                            outcome="resolved",
                            source="anarchy_message_api",
                            lookup_attempted=False,
                            api_lookup_attempted=True,
                            api_lookup_outcome=api_lookup_outcome,
                            sender_uid=sender or None,
                            target_uid=target["uid"],
                            target_uid_available=True,
                            embedded_author_present=bool(embedded),
                            resolved_target_uid=target["uid"],
                            reply_message_reference=reply_id,
                            message_reference=str(
                                message.get("messageId") or message.get("message_id")
                                or message.get("id") or ""
                            )[:160] or None,
                        )
                        return target
                    api_lookup_outcome = "excluded_author"
                    break

        # Recipient identity must come only from Anarchy's current webhook
        # payload or its exact message-read API. Qdrant is an archive, not an
        # identity directory: historical/stale authors must never select a target.
        if has_reference:
            if api_author_confirmed:
                unresolved_source = "quoted_author_excluded"
            elif api_lookup_attempted:
                unresolved_source = "anarchy_api_miss"
            else:
                unresolved_source = "reply_author_not_in_event"
            audit_event(
                "chat.reply_target.resolution",
                room_id=str(room_id),
                command=command,
                outcome="unresolved",
                source=unresolved_source,
                lookup_attempted=False,
                api_lookup_attempted=api_lookup_attempted,
                api_lookup_outcome=api_lookup_outcome,
                sender_uid=sender or None,
                target_uid=None,
                target_uid_available=False,
                embedded_author_present=bool(embedded),
                reply_message_reference=reply_ids[0] if reply_ids else None,
                message_reference=str(
                    message.get("messageId") or message.get("message_id")
                    or message.get("id") or ""
                )[:160] or None,
            )
        return None

    def _mentioned_user(
        self,
        message: dict[str, Any],
        *,
        content: Any | None = None,
    ) -> tuple[str, str] | None:
        """Resolve one recipient UID from native @ metadata or a verified reply."""
        targets = self._command_recipients(message)
        if not targets:
            return None
        target = targets[0]
        return target["uid"], target["name"][:80]

    def _normalize_member_label(value: Any) -> str:
        return mention_system.normalize_member_label(value)
    async def _playlist(self, room_id, uid, name, args, message):
        action, _, rest = args.partition(" ")
        action, rest = action.casefold().strip(), rest.strip()
        if action in {"crear", "create"}:
            ok = self.store.create_playlist(room_id, uid, rest)
            await self._reply(room_id, "Playlist creada." if ok else "No se pudo crear. Nombre único, máximo 48 caracteres.", message)
            return
        if action in {"lista", "listar", "list"}:
            rows = self.store.list_playlists(room_id, uid)
            body = "\n".join(f"• {row['name']} · {row['tracks']} pistas" for row in rows) or "No tienes playlists en esta sala."
            await self._reply(room_id, "🎶 TUS PLAYLISTS\n" + body, message)
            return
        if action in {"agregar", "añadir", "add"}:
            playlist_name, separator, number_text = rest.partition("|")
            try:
                number = int(number_text.strip())
            except ValueError:
                number = 0
            saved = self.voice.search_results.get(room_id) or {}
            items = saved.get("items") or []
            if not separator or saved.get("expires", 0) <= time.monotonic() or not 1 <= number <= len(items):
                await self._reply(room_id, "Usa primero !dj buscar y después !playlist agregar <nombre> | <número>.", message)
                return
            result = self.store.add_playlist_track(room_id, uid, playlist_name.strip(), items[number - 1])
            labels = {"ok": "Pista añadida.", "missing": "No existe esa playlist.", "full": "La playlist alcanzó 40 pistas.", "invalid": "El resultado no contiene metadatos válidos."}
            await self._reply(room_id, labels.get(result, "No pude añadir la pista."), message)
            return
        if action in {"ver", "view"}:
            tracks = self.store.playlist_tracks(room_id, uid, rest)
            if not tracks:
                await self._reply(room_id, "No existe esa playlist o está vacía.", message)
                return
            lines = [f"🎶 PLAYLIST · {rest}"]
            lines.extend(f"{i}. {t['title']} — {t['creator']} · {t['license']}" for i, t in enumerate(tracks, 1))
            await self._reply(room_id, chr(10).join(lines), message)
            return
        if action in {"borrar", "eliminar", "delete"}:
            ok = self.store.delete_playlist(room_id, uid, rest)
            await self._reply(room_id, "Playlist eliminada." if ok else "No encontré esa playlist.", message)
            return
        if action in {"reproducir", "play"}:
            tracks = self.store.playlist_tracks(room_id, uid, rest)
            if not tracks:
                await self._reply(room_id, "No existe esa playlist o está vacía.", message)
                return
            self.voice.search_results[room_id] = {"items": tracks, "expires": time.monotonic() + 600}
            queued = 0
            for index in range(1, len(tracks) + 1):
                ok, _ = await self.voice.enqueue_track(room_id, index, enqueue=True)
                if not ok:
                    break
                queued += 1
            await self._reply(room_id, f"Playlist enviada a la cola: {queued} pista(s).", message)
            return
        await self._reply(room_id, "PLAYLISTS\n!playlist crear <nombre>\n!playlist lista\n!playlist agregar <nombre> | <número>\n!playlist ver|reproducir|borrar <nombre>", message)

    async def _multimedia(self, room_id, uid, name, args, message):
        kind, _, query = args.partition(" ")
        if kind.casefold() not in {"imagen", "video", "audio"} or not query.strip():
            await self._reply(room_id, "Uso: !multimedia imagen|video|audio <búsqueda>.", message)
            return
        await self._reply(room_id, await self.services.multimedia(kind, query), message)

    async def _image_search(self, room_id, uid, name, args, message):
        await self._reply(room_id, await self.services.multimedia("imagen", args), message)

    async def _video_search(self, room_id, uid, name, args, message):
        await self._reply(room_id, await self.services.multimedia("video", args), message)

    async def _audio_search(self, room_id, uid, name, args, message):
        await self._reply(room_id, await self.services.multimedia("audio", args), message)

    async def _admin_panel(self, room_id, uid, name, args, message):
        if not self._is_admin(uid):
            await self._reply(room_id, "No tienes permisos para abrir el panel de administración.", message)
            return
        section = args.casefold().strip().split(maxsplit=1)[0] if args.strip() else "resumen"
        if section == "actividad":
            await self._activity(room_id, uid, name, "", message)
            return
        if section == "antispam":
            await self._antispam(room_id, uid, name, "estado", message)
            return
        if section in {"avisos", "advertencias"}:
            await self._warnings(room_id, uid, name, "", message)
            return
        if section == "historial":
            records = self.store.warnings(room_id)
            lines = ["⚖️ HISTORIAL DE MODERACIÓN"] + [f"#{r['id']} · {safe_display_name(r.get('target_name'))} · {'activa' if r['active'] else 'retirada'} · {r['reason']}" for r in records[:10]]
            await self._reply(room_id, "\n".join(lines) if records else "El historial está vacío.", message)
            return
        if section not in {"resumen", "summary"}:
            await self._reply(room_id, "Uso: !admin resumen|actividad|antispam|avisos|historial.", message)
            return
        activity = self.store.activity_summary(room_id, days=7)
        total = sum(int(row.get("total_messages", 0)) for row in activity)
        antispam = self.store.get_setting(room_id, "antispam_enabled", "1") == "1"
        auto = self.store.get_setting(room_id, "auto_replies_enabled", "1") == "1"
        await self._reply(room_id, f"✦ CENTRO DE ADMINISTRACIÓN · STELLA\nMensajes últimos 7 días: {total}\nAdvertencias: {len(self.store.warnings(room_id))}\nEncuestas: {len(self.store.list_polls(room_id))}\nEventos: {len(self.store.list_events(room_id))}\nAntispam: {'activado' if antispam else 'desactivado'}\nRespuestas automáticas: {'activadas' if auto else 'desactivadas'}", message)

    async def _sources(self, room_id, uid, name, args, message):
        if not self._is_admin(uid):
            await self._reply(room_id, "Solo un administrador puede consultar las fuentes.", message)
            return
        await self._reply(room_id, "FUENTES Y PROVEEDORES\n" + self.ai.status() + "\nInvestigación: DuckDuckGo, Wikipedia, Wikidata, GDELT, OpenAlex, Crossref, arXiv, Europe PMC, NASA, Internet Archive, MusicBrainz y Jamendo.\nMúsica: Internet Archive, Wikimedia Commons, Openverse, ccMixter, Audius y Jamendo. YouTube: búsqueda externa, reproducción oficial fuera de LiveKit.\nMultimedia: Wikimedia Commons e Internet Archive.", message)

    async def _metrics(self, room_id, uid, name, args, message):
        if not self._is_admin(uid):
            await self._reply(room_id, "Solo un administrador puede consultar las métricas.", message)
            return

        values = getattr(self, "metrics", {})
        keys = (
            "webhook_events", "webhook_dispatch_completed",
            "webhook_dispatch_failures", "text_messages_received",
            "commands_received", "ai_requests",
        )
        core = getattr(self, "ai_core", None)
        core_metrics = getattr(core, "metrics", {}) if core is not None else {}
        lines = [
            "📊 MÉTRICAS DE STELLA",
            *(
                f"{key}: {int(core_metrics.get('ai_requests', values.get(key, 0)) if key == 'ai_requests' else values.get(key, 0))}"
                for key in keys
            ),
        ]

        if core is not None:
            try:
                usage = core.token_usage_snapshot()
                providers = core.provider_usage_snapshot()
                lines.extend([
                    "",
                    "🧠 CONSUMO IA · DESDE EL ÚLTIMO ARRANQUE",
                    f"Tokens de entrada: {int(usage.get('input_tokens', 0)):,}",
                    f"Tokens de salida: {int(usage.get('output_tokens', 0)):,}",
                    f"Tokens totales: {int(usage.get('total_tokens', 0)):,}",
                    f"Respuestas con uso informado: {int(usage.get('usage_responses', 0)):,}",
                    f"Promedio por respuesta: {round(float(usage.get('avg_total_tokens_per_response') or 0)):,}",
                    f"Última hora: {int(usage.get('last_hour_tokens', 0)):,} tokens",
                ])
                projected = usage.get("estimated_daily_tokens")
                if projected is not None:
                    lines.append(f"Proyección diaria: {int(projected):,} tokens (estimación)")
                else:
                    lines.append("Proyección diaria: aún no hay suficientes datos.")
                lines.append("Por proveedor/modelo:")
                if providers:
                    for item in providers[:8]:
                        total = int(item.get("input_tokens", 0)) + int(item.get("output_tokens", 0))
                        row = (
                            f"• {str(item.get('provider', 'Proveedor'))[:32]} / "
                            f"{str(item.get('model', 'modelo'))[:42]}: {total:,} tokens "
                            f"({int(item.get('responses', 0))} respuestas)"
                        )
                        if item.get("cost_known"):
                            row += f" · USD {float(item.get('estimated_cost_usd', 0)):.6f} estimados"
                        else:
                            row += " · coste no configurado"
                        lines.append(row)
                else:
                    lines.append("• Todavía no hay respuestas con tokens reportados.")
                lines.append("Nota: los contadores se reinician al reiniciarse el proceso; no equivalen al historial de facturación del proveedor.")
            except Exception as exc:
                log.warning("AI usage report failed (%s).", type(exc).__name__)
                lines.extend(["", "Consumo IA: no se pudo leer el contador en este momento."])

        await self._reply(room_id, "\n".join(lines), message)

    async def _autotest(self, room_id, uid, name, args, message):
        if not self._is_admin(uid):
            await self._reply(room_id, "Solo un administrador puede ejecutar el autotest.", message)
            return
        command_suggestion = suggest_command("ayudaa", {"ayuda", "ping"})
        checks = [
            ("calculadora", calculate("2 + 2") == "4"),
            (
                "sugerencia de comandos",
                command_suggestion is not None
                and command_suggestion[0] == "ayuda"
                and command_suggestion[1] >= 86,
            ),
            (
                "silencio global",
                self._is_silence_request("No le hables a nadie")
                and self._is_silence_request("Stella, no le hables a nadie")
                and self._is_resume_request("Ya puedes volver a hablar"),
            ),
            ("fecha", bool(datetime_text("America/Santiago"))),
            ("perfil de usuario", self.store.get_profile(uid) is not None),
        ]
        passed = sum(1 for _, ok in checks if ok)
        lines = [f"AUTOTEST STELLA · {passed}/{len(checks)} correctas"]
        lines.extend(("✓ " if ok else "✗ ") + label for label, ok in checks)
        await self._reply(room_id, "\n".join(lines), message)

    async def _rooms(self, room_id, uid, name, args, message):
        active = sorted(self.voice.rooms)
        if not active:
            await self._reply(room_id, "No hay salas de voz activas en este proceso. Usa !join para conectar a Stella a la llamada de esta sala.", message)
            return
        lines = ["🎙️ SALAS DE VOZ ACTIVAS"]
        lines.extend(f"• {room}" for room in active[:20])
        await self._reply(room_id, "\n".join(lines), message)

    async def _bot_profile(self, room_id, uid, name, args, message):
        if not self._is_admin(uid):
            await self._reply(room_id, "No tienes permisos para modificar el perfil de Stella.", message)
            return
        parts = args.split("|", 1)
        display_name = parts[0].strip()
        status = parts[1].strip() if len(parts) > 1 else None
        if not 2 <= len(display_name) <= 32 or (status is not None and len(status) > 40):
            await self._reply(room_id, "Uso: !perfilbot Nombre | Estado (estado opcional; usa - para borrarlo).", message)
            return
        result = await self.platform.request("PATCH", "/me", json_body={"name": display_name, "status": None if status == "-" else status, "commandPrefix": self.settings.command_prefix})
        await self._reply(room_id, "Perfil de Stella actualizado." if result.get("ok") else f"No pude actualizar el perfil de Stella (HTTP {result.get('status')}).", message)

    async def _bot_avatar(self, room_id, uid, name, args, message):
        if not self._is_admin(uid):
            await self._reply(room_id, "No tienes permisos para cambiar el avatar de Stella.", message)
            return
        if not args.strip():
            await self._reply(room_id, "Uso: !avatarbot <URL HTTPS de imagen directa>. Formatos: PNG, JPG, WebP o GIF; máximo 512 KB. Hosts admitidos: Wikimedia Commons, Imgur, Unsplash y Pexels.", message)
            return
        try:
            content, mime, details = await self.services.fetch_avatar_image(args.strip().strip("<>"))
        except (ValueError, RuntimeError, httpx.HTTPError) as exc:
            await self._reply(room_id, f"No pude validar el avatar: {str(exc)[:220]}", message)
            return
        result = await self.platform.upload_bytes("/me/icon", content, mime)
        if result.get("ok"):
            await self._reply(room_id, f"Avatar de Stella actualizado ({details['format']} · {details['width']}×{details['height']}).", message)
        else:
            await self._reply(room_id, f"Anarchy no aceptó el avatar (HTTP {result.get('status')}). No se aplicaron cambios.", message)

    async def _music_volume(self, room_id, uid, name, args, message):
        state = self.voice.rooms.get(room_id)
        current = round(float(state.get("music_volume", 0.8)) * 100) if state else 80
        if not args.strip():
            await self._reply(room_id, f"Volumen musical actual: {current}%. Uso: !volumen <0-100>.", message)
            return
        try:
            value = int(args.strip())
        except ValueError:
            await self._reply(room_id, "El volumen debe ser un número entre 0 y 100.", message)
            return
        await self._reply(room_id, await self.voice.set_music_volume(room_id, value), message)

    async def _music_volume_up(self, room_id, uid, name, args, message):
        state = self.voice.rooms.get(room_id)
        current = round(float(state.get("music_volume", 0.8)) * 100) if state else 80
        step_text = args.strip()
        if step_text and not re.fullmatch(r"\d+", step_text):
            await self._reply(room_id, "Indica cuánto subir el volumen con un entero positivo (1-100).", message)
            return
        step = int(step_text) if step_text else 10
        if not 1 <= step <= 100:
            await self._reply(room_id, "El incremento debe estar entre 1 y 100.", message)
            return
        await self._reply(room_id, await self.voice.set_music_volume(room_id, min(100, current + step)), message)

    async def _music_volume_down(self, room_id, uid, name, args, message):
        state = self.voice.rooms.get(room_id)
        current = round(float(state.get("music_volume", 0.8)) * 100) if state else 80
        step_text = args.strip()
        if step_text and not re.fullmatch(r"\d+", step_text):
            await self._reply(room_id, "Indica cuánto bajar el volumen con un entero positivo (1-100).", message)
            return
        step = int(step_text) if step_text else 10
        if not 1 <= step <= 100:
            await self._reply(room_id, "La reducción debe estar entre 1 y 100.", message)
            return
        await self._reply(room_id, await self.voice.set_music_volume(room_id, max(0, current - step)), message)

    async def _music_mute(self, room_id, uid, name, args, message):
        await self._reply(room_id, await self.voice.set_music_volume(room_id, 0), message)

    async def _tts_volume(self, room_id, uid, name, args, message):
        state = self.voice.rooms.get(room_id)
        if not state:
            await self._reply(room_id, "No hay una llamada activa. Usa !join.", message)
            return
        if not args.strip():
            await self._reply(room_id, f"Volumen de lectura: {round(float(state.get('tts_volume', 0.75))*100)}%.", message)
            return
        await self._reply(room_id, await self.voice.configure_tts(room_id, "volumen", args.strip()), message)

    async def _tts_volume_up(self, room_id, uid, name, args, message):
        state = self.voice.rooms.get(room_id)
        if not state:
            await self._reply(room_id, "No hay una llamada activa. Usa !join.", message)
            return
        current = round(float(state.get("tts_volume", 0.75)) * 100)
        step_text = args.strip()
        if step_text and not re.fullmatch(r"\d+", step_text):
            await self._reply(room_id, "Indica cuánto subir el volumen de lectura con un entero positivo (1-100).", message)
            return
        step = int(step_text) if step_text else 10
        if not 1 <= step <= 100:
            await self._reply(room_id, "El incremento debe estar entre 1 y 100.", message)
            return
        await self._reply(room_id, await self.voice.configure_tts(room_id, "volumen", str(min(100, current + step))), message)

    async def _tts_volume_down(self, room_id, uid, name, args, message):
        state = self.voice.rooms.get(room_id)
        if not state:
            await self._reply(room_id, "No hay una llamada activa. Usa !join.", message)
            return
        current = round(float(state.get("tts_volume", 0.75)) * 100)
        step_text = args.strip()
        if step_text and not re.fullmatch(r"\d+", step_text):
            await self._reply(room_id, "Indica cuánto bajar el volumen de lectura con un entero positivo (1-100).", message)
            return
        step = int(step_text) if step_text else 10
        if not 1 <= step <= 100:
            await self._reply(room_id, "La reducción debe estar entre 1 y 100.", message)
            return
        await self._reply(room_id, await self.voice.configure_tts(room_id, "volumen", str(max(0, current - step))), message)

    async def _tts_mute(self, room_id, uid, name, args, message):
        state = self.voice.rooms.get(room_id)
        if not state:
            await self._reply(room_id, "No hay una llamada activa. Usa !join.", message)
            return
        await self._reply(room_id, await self.voice.configure_tts(room_id, "volumen", "0"), message)

    async def _spelling(self, room_id, uid, name, args, message):
        correction = detect_spanish_spelling_issues(args)
        if not correction:
            await self._reply(room_id, "No detecté errores ortográficos claros. No corrijo jerga, nombres propios ni expresiones ambiguas.", message)
            return
        changes = ", ".join(f"{before} → {after}" for before, after in correction.corrections)
        await self._reply(room_id, f"✍️ Corrección sugerida:\n{correction.corrected_text}\nCambios: {changes}", message)

    async def _profile(self, room_id, uid, name, args, message):
        target = self._mentioned_user({**message, "content": str(args or "")})
        if not target and self._has_recipient_target_intent(message):
            await self._reply(
                room_id,
                "No pude identificar esa cuenta. Selecciona la mención desde Anarchy "
                "o responde directamente a un mensaje de esa persona.",
                message,
            )
            return
        target_uid, target_name = target if target else (uid, name)
        profile = self.store.get_profile(target_uid)
        if not profile:
            await self._reply(room_id, "Todavía no hay un perfil disponible para esa persona.", message)
            return
        title = safe_display_name(profile.get("custom_title"), fallback="", max_length=32)
        await self._reply(
            room_id,
            f"👤 PERFIL · {safe_display_name(profile.get('nickname'))}"
            + (f"\n✦ {title}" if title else "")
            + f"\nUID: {target_uid}\nBiografía: {profile['bio'] or 'Sin biografía'}"
            + f"\nEstado: {profile['status'] or 'Sin estado'}\nPuntos: {profile['points']}",
            message,
        )

    async def _shop(self, room_id, uid, name, args, message):
        action = str(args or "").strip().casefold()
        profile = await asyncio.to_thread(self.store.get_profile, uid)
        if not profile:
            await self._reply(room_id, "Primero necesitas crear tu perfil con !perfil.", message)
            return
        if action in {"", "ver", "lista", "catalogo", "catálogo"}:
            state = "Desbloqueado" if profile.get("custom_title_unlocked") else "Disponible"
            await self._reply(
                room_id,
                "🛍️ TIENDA DE STELLA\n"
                f"1. Título personalizado de perfil · 1.000.000 puntos · {state}\n"
                "Compra una sola vez; después podrás cambiarlo gratis con !titulo <texto>.",
                message,
            )
            return
        if action not in {"comprar titulo", "comprar título", "titulo", "título"}:
            await self._reply(room_id, "Uso: !tienda o !tienda comprar titulo.", message)
            return
        status, balance = await asyncio.to_thread(
            self.store.purchase_custom_title, uid, 1_000_000,
            operation_id=str(message.get("_stella_event_id") or "").strip() or None,
        )
        if status == "ok":
            await self._reply(room_id, f"✦ Desbloqueaste el título personalizado. Saldo: {balance:,} puntos. Usa !titulo <texto> para configurarlo.".replace(",", "."), message)
        elif status == "owned":
            await self._reply(room_id, "Ya tienes desbloqueado el título personalizado. Puedes cambiarlo gratis con !titulo <texto>.", message)
        elif status == "duplicate":
            await self._reply(room_id, "Esta compra ya fue procesada o el identificador del evento no coincide; no se volvió a cobrar.", message)
        elif status == "insufficient":
            await self._reply(room_id, f"No tienes suficientes puntos. Necesitas 1.000.000 y tienes {balance:,}.".replace(",", "."), message)
        elif status == "missing":
            await self._reply(room_id, "Primero necesitas crear tu perfil con !perfil.", message)
        else:
            await self._reply(room_id, "No pude confirmar la compra; no se descontaron puntos.", message)

    async def _custom_title(self, room_id, uid, name, args, message):
        value = str(args or "").strip()
        if not value:
            profile = await asyncio.to_thread(self.store.get_profile, uid) or {}
            current = str(profile.get("custom_title") or "").strip()
            await self._reply(
                room_id,
                f"Tu título actual: {current or 'Ninguno'}. Uso: !titulo <texto> (máximo 32 caracteres) o !titulo - para quitarlo.",
                message,
            )
            return
        status, title = await asyncio.to_thread(
            self.store.set_custom_title, uid, "" if value == "-" else value
        )
        if status == "ok":
            await self._reply(room_id, f"Título actualizado: {title or 'eliminado'}.", message)
        elif status == "locked":
            await self._reply(room_id, "Primero desbloquea el título personalizado en !tienda por 1.000.000 puntos.", message)
        elif status == "invalid":
            await self._reply(room_id, "El título admite hasta 32 caracteres y no permite saltos de línea ni caracteres de control.", message)
        else:
            await self._reply(room_id, "Primero necesitas crear tu perfil con !perfil.", message)

    async def _economy_audit(self, room_id, uid, name, args, message):
        authorized = self._is_owner(uid)
        _audit_admin_operation("auditarconomia", room_id, authorized)
        if not authorized:
            await self._reply(room_id, "Este comando está reservado al propietario de Stella.", message)
            return
        report = await asyncio.to_thread(self.store.economy_integrity_check)
        problems = sum(
            int(report[key]) for key in (
                "negative_wallets", "negative_banks", "invalid_balances",
                "legacy_mismatches", "invalid_work_windows",
            )
        )
        await self._reply(
            room_id,
            "🔎 AUDITORÍA DE ECONOMÍA\n"
            f"Cuentas revisadas: {report['accounts']}\n"
            f"Saldos negativos en cartera: {report['negative_wallets']}\n"
            f"Saldos negativos en banco: {report['negative_banks']}\n"
            f"Saldos inválidos: {report['invalid_balances']}\n"
            f"Desajustes de compatibilidad: {report['legacy_mismatches']}\n"
            f"Límites de trabajo inválidos: {report['invalid_work_windows']}\n"
            + ("Se detectaron inconsistencias; requiere revisión." if problems else "Integridad correcta."),
            message,
        )

    async def _bio(self, room_id, uid, name, args, message):
        value = args.strip()
        if not value:
            profile = self.store.get_profile(uid) or {}
            await self._reply(room_id, f"Tu biografía: {profile.get('bio') or 'Sin biografía'}\nUso: !bio <texto> (o !bio - para borrarla).", message)
            return
        value = "" if value == "-" else value
        if len(value) > 300:
            await self._reply(room_id, "La biografía admite hasta 300 caracteres.", message)
            return
        self.store.update_profile(uid, bio=value)
        await self._reply(room_id, "Biografía actualizada." if value else "Biografía eliminada.", message)

    async def _my_status(self, room_id, uid, name, args, message):
        value = args.strip()
        if not value:
            profile = self.store.get_profile(uid) or {}
            await self._reply(room_id, f"Tu estado: {profile.get('status') or 'Sin estado'}\nUso: !miestado <texto> (o !miestado - para borrarlo).", message)
            return
        value = "" if value == "-" else value
        if len(value) > 80:
            await self._reply(room_id, "El estado admite hasta 80 caracteres.", message)
            return
        self.store.update_profile(uid, status=value)
        await self._reply(room_id, "Estado actualizado." if value else "Estado eliminado.", message)

    async def _points(self, room_id, uid, name, args, message):
        wallet, bank = await asyncio.gather(
            asyncio.to_thread(self.store.points_balance, uid),
            asyncio.to_thread(self.store.bank_balance, uid),
        )
        await self._reply(
            room_id,
            f"💰 {name}, tienes {wallet} puntos disponibles y {bank} en el banco. Total: {wallet + bank}.",
            message,
        )

    async def _movements(self, room_id, uid, name, args, message):
        raw_limit = str(args or "").strip()
        limit = 10
        if raw_limit:
            if not raw_limit.isdigit() or not 1 <= int(raw_limit) <= 20:
                await self._reply(room_id, "Uso: !movimientos [cantidad de 1 a 20].", message)
                return
            limit = int(raw_limit)
        rows = await asyncio.to_thread(self.store.economy_transactions_for_user, uid, limit)
        if not rows:
            await self._reply(room_id, "Todavía no tienes movimientos económicos registrados.", message)
            return
        lines = [f"📒 MOVIMIENTOS · {name} · ÚLTIMOS {len(rows)}"]
        for row in rows:
            stamp = time.strftime("%d/%m %H:%M", time.localtime(float(row["created_at"])))
            changes = []
            if int(row["delta"]):
                value = f"{abs(int(row['delta'])):,}".replace(",", ".")
                changes.append(f"Cartera {'+' if int(row['delta']) > 0 else '-'}{value}")
            if int(row["bank_delta"]):
                value = f"{abs(int(row['bank_delta'])):,}".replace(",", ".")
                changes.append(f"Banco {'+' if int(row['bank_delta']) > 0 else '-'}{value}")
            lines.append(f"• {stamp} · {row['summary']} · {' / '.join(changes) or 'Sin variación visible'}")
        await self._reply(room_id, "\n".join(lines), message)

    async def _economy_admin(self, room_id, uid, name, args, message):
        authorized = self._is_owner(uid)
        _audit_admin_operation("economy_stats", room_id, authorized)
        if not authorized:
            await self._reply(room_id, "Este comando está reservado al propietario de Stella.", message)
            return
        stats = await asyncio.to_thread(self.store.economy_stats)
        ranking = await asyncio.to_thread(self.store.points_ranking, 3)
        fmt = lambda value: f"{int(value):,}".replace(",", ".")
        lines = [
            "📊 ECONOMÍA GLOBAL · STELLA",
            f"Cuentas registradas: {stats['accounts']}",
            f"Puntos disponibles: {fmt(stats['wallet_total'])}",
            f"Puntos en bancos: {fmt(stats['bank_total'])}",
            f"Patrimonio total: {fmt(stats['total_wealth'])}",
            f"Movimientos registrados: {stats['transactions']}",
            "ÚLTIMAS 24 HORAS",
            f"Entradas a carteras: +{fmt(stats['wallet_in_24h'])}",
            f"Salidas de carteras: -{fmt(stats['wallet_out_24h'])}",
            f"Depósitos en bancos: +{fmt(stats['bank_in_24h'])}",
            f"Retiros de bancos: -{fmt(stats['bank_out_24h'])}",
        ]
        if ranking:
            lines.append("MAYOR PATRIMONIO")
            lines.extend(f"{i}. {safe_display_name(row.get('nickname'))} · {fmt(row['points'])} pts" for i, row in enumerate(ranking, 1))
        await self._reply(room_id, "\n".join(lines), message)

    async def _ranking(self, room_id, uid, name, args, message):
        rows = self.store.points_ranking()
        if not rows:
            await self._reply(room_id, "Todavía no hay posiciones en el ranking.", message)
            return
        lines = ["🏆 RANKING DE PUNTOS"]
        lines.extend(f"{i}. {safe_display_name(row.get('nickname'))} · {row['points']} pts" for i, row in enumerate(rows, 1))
        await self._reply(room_id, "\n".join(lines), message)

    async def _roulette(self, room_id, uid, name, args, message):
        """European roulette using community points only; no real-money wagering."""
        parts = str(args or "").strip().casefold().split()
        prefix = getattr(getattr(self, "settings", None), "command_prefix", "!")
        if len(parts) != 2:
            await self._reply(
                room_id,
                "🎰 RULETA EUROPEA · 0–36\n"
                f"Uso: {prefix}ruleta <cantidad> <apuesta>\n"
                "Apuestas: rojo, negro, par, impar, bajo (1–18), alto (19–36) "
                "o un número del 0 al 36.\n"
                "Pagos: número 35:1 · demás apuestas 1:1. Solo puntos virtuales.",
                message,
            )
            return
        amount_token = parts[0].casefold()
        if amount_token == "todo":
            wager = await asyncio.to_thread(self.store.points_balance, uid)
        elif re.fullmatch(r"(?:\d{1,3}(?:[.,]\d{3})+|\d+)", amount_token):
            wager = int(re.sub(r"[.,]", "", amount_token))
        else:
            await self._reply(room_id, f"Indica una cantidad válida o 'todo'. Ejemplo: {prefix}ruleta todo rojo.", message)
            return
        if wager <= 0:
            await self._reply(room_id, "La apuesta debe ser mayor que cero.", message)
            return
        bet = parts[1]
        valid = {"rojo", "negro", "par", "impar", "bajo", "alto"}
        if bet not in valid and not (re.fullmatch(r"\d{1,2}", bet) and 0 <= int(bet) <= 36):
            await self._reply(room_id, "Apuesta no válida. Usa rojo, negro, par, impar, bajo, alto o un número del 0 al 36.", message)
            return
        number = random.randint(0, 36)
        red = {1,3,5,7,9,12,14,16,18,19,21,23,25,27,30,32,34,36}
        if bet.isdigit():
            won = number == int(bet)
            payout = wager * 36 if won else 0
            label = f"el número {bet}"
            odds = "35:1"
        else:
            won = (
                (bet == "rojo" and number in red)
                or (bet == "negro" and number != 0 and number not in red)
                or (bet == "par" and number != 0 and number % 2 == 0)
                or (bet == "impar" and number % 2 == 1)
                or (bet == "bajo" and 1 <= number <= 18)
                or (bet == "alto" and 19 <= number <= 36)
            )
            payout = wager * 2 if won else 0
            label = bet
            odds = "1:1"
        operation_id = str(message.get("_stella_event_id") or "").strip() or None
        status, balance, settlement = await asyncio.to_thread(
            self.store.settle_roulette_once,
            uid, wager, payout,
            operation_id=operation_id,
            details={"number": number, "bet": bet, "won": won},
        )
        if status == "ok" and settlement:
            saved_details = settlement.get("details") if isinstance(settlement.get("details"), dict) else {}
            number = int(saved_details.get("number", number))
            bet = str(saved_details.get("bet", bet))
            won = bool(saved_details.get("won", won))
            wager = int(settlement.get("wager", wager))
            payout = int(settlement.get("payout", payout))
        if status == "insufficient":
            await self._reply(room_id, f"No tienes suficientes puntos. Saldo: {balance}; apuesta: {wager}.", message)
            return
        if status != "ok":
            await self._reply(room_id, "No pude procesar la apuesta. No se modificó tu saldo.", message)
            return
        color = "🟢 VERDE" if number == 0 else ("🔴 ROJO" if number in red else "⚫ NEGRO")
        if won:
            net = payout - wager
            outcome = f"GANASTE +{net} puntos (pago total: {payout})."
        else:
            outcome = f"Perdiste {wager} puntos."
        await self._reply(
            room_id,
            f"🎰 RULETA · {number} {color}\n"
            f"Apuesta: {label} · cuota {odds} · {wager} puntos\n"
            f"{outcome}\nSaldo: {balance} puntos.",
            message,
        )

    async def _bet_challenge(self, room_id, uid, name, args, message):
        target = self._mentioned_user({**message, "content": str(args or "")})
        clean_args = "".join(
            char for char in str(args or "")
            if unicodedata.category(char) not in {"Cf", "Cc"}
        ).strip()
        amount_match = re.search(
            r"(?:^|\s)(todo|\d{1,3}(?:[.,\s]\d{3})+|\d+)\s*$",
            clean_args,
            re.IGNORECASE,
        )
        amount_text = amount_match.group(1).casefold() if amount_match else ""
        if not target or not amount_text:
            await self._reply(room_id, "Uso: !apostar <puntos|todo>. Responde al mensaje de la persona que quieres retar; deberá aceptar.", message)
            return
        stake = await asyncio.to_thread(self.store.points_balance, uid) if amount_text == "todo" else int(re.sub(r"[.,\s]", "", amount_text))
        if target[0] == uid:
            await self._reply(room_id, "No puedes retarte a ti mismo.", message)
            return
        status, wager_id, balance = await asyncio.to_thread(
            self.store.create_point_wager, room_id, uid, name, target[0], target[1], stake
        )
        if status == "invalid":
            await self._reply(room_id, "La apuesta debe ser de al menos 10 puntos y no superar tu saldo disponible.", message)
        elif status == "missing":
            await self._reply(room_id, "Ambas personas necesitan tener un perfil y saldo registrado. Usa !puntos primero.", message)
        elif status == "insufficient":
            await self._reply(room_id, f"No tienes suficientes puntos. Saldo: {balance}.", message)
        else:
            await self._reply(room_id,
                f"🎲 RETO DE DADOS · #{wager_id}\n{name} reta a {target[1]} por {stake} puntos.\n"
                f"Cada participante lanza dos dados durante 10 rondas; gana la suma total más alta y se lleva el pozo de {stake * 2}.\n"
                f"{target[1]}, acepta con !aceptarapuesta {wager_id} o rechaza con !rechazarapuesta {wager_id}.\n"
                "El reto caduca en 10 minutos. Los puntos del retador quedan reservados.", message)

    async def _accept_bet(self, room_id, uid, name, args, message):
        try:
            wager_id = int(str(args or "").strip())
        except ValueError:
            await self._reply(room_id, "Uso: !aceptarapuesta <ID del reto>.", message)
            return
        # Ten rounds, two six-sided dice per participant per round.
        challenger_roll = sum(random.randint(1, 6) for _ in range(20))
        target_roll = sum(random.randint(1, 6) for _ in range(20))
        status, wager = await asyncio.to_thread(
            self.store.accept_point_wager, room_id, wager_id, uid, challenger_roll, target_roll
        )
        if status == "not_target":
            await self._reply(room_id, "Solo la persona retada puede aceptar esta apuesta.", message)
        elif status == "insufficient":
            await self._reply(room_id, f"No tienes puntos suficientes para cubrir {wager.get('stake', 0)}.", message)
        elif status == "closed":
            await self._reply(room_id, "Ese reto ya fue resuelto, rechazado o caducó.", message)
        elif status != "ok":
            await self._reply(room_id, "No encontré ese reto en esta sala.", message)
        elif wager["status"] == "tie":
            await self._reply(room_id, f"🎲 EMPATE · #{wager_id}\n{safe_display_name(wager.get('challenger_name'))}: {wager['challenger_roll']}/120 · {name}: {wager['target_roll']}/120\nSe devolvieron los {wager['stake']} puntos a cada participante.", message)
        else:
            winner = safe_display_name(wager.get("challenger_name")) if wager["winner_uid"] == wager["challenger_uid"] else name
            loser = name if wager["winner_uid"] == wager["challenger_uid"] else safe_display_name(wager.get("challenger_name"))
            await self._reply(room_id, f"🎲 RESULTADO · #{wager_id}\n{safe_display_name(wager.get('challenger_name'))}: {wager['challenger_roll']}/120 · {name}: {wager['target_roll']}/120\n🏆 {winner} gana {wager['stake'] * 2} puntos. {loser} pierde su apuesta. ¡Bien jugado!", message)

    async def _reject_bet(self, room_id, uid, name, args, message):
        try:
            wager_id = int(str(args or "").strip())
        except ValueError:
            await self._reply(room_id, "Uso: !rechazarapuesta <ID del reto>.", message)
            return
        status, wager = await asyncio.to_thread(
            self.store.reject_point_wager, room_id, wager_id, uid
        )
        if status == "not_target":
            reply = "Solo la persona retada puede rechazar esta apuesta."
        elif status == "closed":
            reply = "Ese reto ya no está pendiente."
        elif status != "ok":
            reply = "No encontré ese reto en esta sala."
        else:
            reply = f"🚫 Reto #{wager_id} rechazado. Se devolvieron {wager['stake']} puntos a {safe_display_name(wager.get('challenger_name'))}."
        await self._reply(room_id, reply, message)

    async def _bet_history(self, room_id, uid, name, args, message):
        rows = self.store.point_wager_history(uid)
        if not rows:
            await self._reply(room_id, "Todavía no tienes apuestas registradas. ¡Puedes iniciar una respondiendo al mensaje de la persona con !apostar <puntos>!", message)
            return
        labels = {"pending": "pendiente", "settled": "resuelta", "tie": "empate", "rejected": "rechazada", "expired": "caducada"}
        lines = ["🎲 TUS APUESTAS · ÚLTIMOS 5"]
        for row in rows:
            lines.append(f"#{row['id']} · {safe_display_name(row.get('challenger_name'))} vs {safe_display_name(row.get('target_name'))} · {row['stake']} pts · {labels.get(row['status'], row['status'])}")
        await self._reply(room_id, "\n".join(lines), message)

    async def _daily(self, room_id, uid, name, args, message):
        ok, result = await asyncio.to_thread(
            self.store.claim_reward, uid, "daily", 5000, 86400,
            operation_id=str(message.get("_stella_event_id") or "").strip() or None,
        )
        if ok:
            await self._reply(room_id, f"🎁 Recompensa diaria: +5.000 puntos. Saldo: {result:,}.".replace(",", "."), message)
        elif result == -1:
            await self._reply(room_id, "No pude encontrar tu perfil para entregar la recompensa. Vuelve a intentarlo.", message)
        elif result == -2:
            await self._reply(room_id, "Tu saldo alcanzó el límite técnico de almacenamiento; no se entregó la recompensa.", message)
        elif result == -3:
            await self._reply(room_id, "Este evento ya fue procesado; no se volvió a entregar la recompensa.", message)
        else:
            hours, remainder = divmod(result, 3600)
            minutes, seconds = divmod(remainder, 60)
            await self._reply(room_id, f"Ya reclamaste tu recompensa diaria. Vuelve en {hours} h {minutes} min {seconds} s.", message)

    async def _work(self, room_id, uid, name, args, message):
        status, balance, paid, earned, wait = await asyncio.to_thread(
            self.store.claim_work_reward, uid, 10_000, 30, 50_000,
            operation_id=str(message.get("_stella_event_id") or "").strip() or None,
        )
        if status == "ok":
            await self._reply(
                room_id,
                f"🧰 Trabajo completado: +{paid} puntos. Progreso del límite: {earned:,} / 50.000. Saldo: {balance:,}.".replace(",", "."),
                message,
            )
        elif status == "missing":
            await self._reply(room_id, "No pude encontrar tu perfil para pagarte el trabajo. Vuelve a intentarlo.", message)
        elif status == "overflow":
            await self._reply(room_id, "Tu saldo alcanzó el límite técnico de almacenamiento; no se entregaron puntos.", message)
        elif status == "capped":
            await self._reply(room_id, "Ya alcanzaste el tope de 50.000 puntos por trabajo en este período de 24 horas. Tu límite se renovará automáticamente.", message)
        elif status == "cooldown":
            await self._reply(room_id, f"Necesitas esperar {wait} segundos antes de volver a trabajar.", message)
        elif status == "duplicate":
            await self._reply(room_id, "Este evento de trabajo ya fue procesado; no se abonaron puntos otra vez.", message)
        else:
            await self._reply(room_id, "No pude procesar el salario; no se modificó tu saldo.", message)

    async def _give_points(self, room_id, uid, name, args, message):
        """Grant virtual points to a member; strictly restricted to SINNER_UID."""
        authorized = self._is_owner(uid)
        _audit_admin_operation("grant_points", room_id, authorized)
        if not authorized:
            await self._reply(room_id, "Este comando está reservado al propietario de Stella.", message)
            return
        # Accept plain integers and Spanish-style thousands separators
        # (10.000 / 10,000 / 10 000) without interpreting decimals.
        clean_args = "".join(
            char for char in str(args or "")
            if unicodedata.category(char) not in {"Cf", "Cc"}
        ).strip()
        amount_match = re.search(
            r"(?:^|\s)(\d{1,3}(?:[.,\s]\d{3})+|\d+)\s*$",
            clean_args,
        )
        recipient_args = (
            clean_args[:amount_match.start()].strip()
            if amount_match else clean_args
        )
        # A tuple is reserved for direct internal calls and test fixtures.
        # Incoming Anarchy messages always resolve through native mention/reply UIDs.
        internal_target = message.get("target")
        if (
            isinstance(internal_target, tuple)
            and len(internal_target) == 2
            and str(internal_target[0] or "").strip()
        ):
            target = (
                str(internal_target[0]).strip(),
                str(internal_target[1] or internal_target[0]).strip()[:80],
            )
        else:
            target = self._mentioned_user(message)
        if not target or not amount_match:
            prefix = getattr(getattr(self, "settings", None), "command_prefix", "!")
            await self._reply(
                room_id,
                f"Uso: {prefix}regalarpuntos <cantidad>. Responde al mensaje de la persona e indica la cantidad (ej. 10.000).",
                message,
            )
            return
        if target[0] == uid:
            await self._reply(room_id, "No puedes regalarte puntos a ti mismo.", message)
            return
        amount = int(re.sub(r"[.,\s]", "", amount_match.group(1)))
        if amount <= 0:
            await self._reply(room_id, "La cantidad debe ser mayor que cero.", message)
            return
        operation_id = str(message.get("_stella_event_id") or "").strip() or None
        status, balance = await asyncio.to_thread(
            self.store.grant_points, target[0], target[1], amount,
            operation_id=operation_id,
        )
        if status == "overflow":
            await self._reply(room_id, "El saldo de esa cuenta alcanzaría el límite técnico de almacenamiento.", message)
        elif status != "ok":
            await self._reply(room_id, "No pude entregar los puntos; no se modificó el saldo.", message)
        else:
            await self._reply(
                room_id,
                f"🎁 {name} entregó {amount} puntos a {target[1]}. Nuevo saldo: {balance} puntos.",
                message,
            )

    async def _give_self_points(self, room_id, uid, name, args, message):
        """Owner-only mint points to the owner's own account."""
        authorized = self._is_owner(uid)
        _audit_admin_operation("grant_self_points", room_id, authorized)
        if not authorized:
            await self._reply(room_id, "Este comando está reservado al propietario de Stella.", message)
            return
        clean = "".join(ch for ch in str(args or "") if unicodedata.category(ch) not in {"Cf", "Cc"}).strip()
        match = re.fullmatch(r"(\d{1,3}(?:[.,\s]\d{3})+|\d+)", clean)
        if not match:
            prefix = getattr(getattr(self, "settings", None), "command_prefix", "!")
            await self._reply(room_id, f"Uso: {prefix}darmepuntos <cantidad> (ej. 10.000).", message)
            return
        amount = int(re.sub(r"[.,\s]", "", match.group(1)))
        if amount <= 0:
            await self._reply(room_id, "La cantidad debe ser mayor que cero.", message)
            return
        status, balance = await asyncio.to_thread(self.store.grant_points, uid, name, amount, operation_id=str(message.get("_stella_event_id") or "").strip() or None)
        if status == "ok":
            await self._reply(room_id, f"✨ Te añadiste {amount} puntos. Tu nuevo saldo: {balance}.", message)
        else:
            await self._reply(room_id, "No pude añadir los puntos; no se modificó tu saldo.", message)

    async def _remove_points(self, room_id, uid, name, args, message):
        """Owner-only point removal; global reset requires an explicit confirmation word."""
        authorized = self._is_owner(uid)
        _audit_admin_operation("remove_points", room_id, authorized)
        if not authorized:
            await self._reply(room_id, "Este comando está reservado al propietario de Stella.", message)
            return
        clean = "".join(ch for ch in str(args or "") if unicodedata.category(ch) not in {"Cf", "Cc"}).strip()
        prefix = getattr(getattr(self, "settings", None), "command_prefix", "!")
        if re.fullmatch(r"todos\s+CONFIRMAR", clean, flags=re.IGNORECASE):
            status, count = await asyncio.to_thread(self.store.clear_all_points)
            if status == "ok":
                await self._reply(room_id, f"Se reiniciaron los puntos de {count} cuentas. Todos los saldos están en cero.", message)
            else:
                await self._reply(room_id, "No pude reiniciar los puntos.", message)
            return
        target = self._mentioned_user({**message, "content": str(args or "")})
        amount_match = re.search(r"(?:^|\s)(\d{1,3}(?:[.,\s]\d{3})+|\d+)\s*$", clean)
        if not target:
            await self._reply(room_id, f"Uso: {prefix}quitarpuntos <cantidad|todo>. Responde al mensaje de la persona. Para reiniciar todos los saldos: {prefix}quitarpuntos todos CONFIRMAR.", message)
            return
        clear_target = clean.casefold().endswith(" todo")
        if not clear_target and not amount_match:
            await self._reply(room_id, f"Indica una cantidad o escribe 'todo'. Responde al mensaje de la persona con {prefix}quitarpuntos.", message)
            return
        amount = None if clear_target else int(re.sub(r"[.,\s]", "", amount_match.group(1)))
        if amount is not None and amount <= 0:
            await self._reply(room_id, "La cantidad debe ser mayor que cero.", message)
            return
        status, balance = await asyncio.to_thread(self.store.remove_points, target[0], amount)
        if status == "missing":
            await self._reply(room_id, "Ese usuario no tiene una cuenta de puntos registrada.", message)
        elif status != "ok":
            await self._reply(room_id, "No pude retirar los puntos; no se modificó el saldo.", message)
        else:
            await self._reply(room_id, f"Se retiraron puntos a {target[1]}. Nuevo saldo: {balance}.", message)

    async def _remove_bank_points(self, room_id, uid, name, args, message):
        """Owner-only removal of banked points; the member's wallet is untouched."""
        authorized = self._is_owner(uid)
        _audit_admin_operation("remove_bank_points", room_id, authorized)
        if not authorized:
            await self._reply(room_id, "Este comando está reservado al propietario de Stella.", message)
            return

        clean = "".join(
            char for char in str(args or "")
            if unicodedata.category(char) not in {"Cf", "Cc"}
        ).strip()
        prefix = getattr(getattr(self, "settings", None), "command_prefix", "!")
        target = self._mentioned_user({**message, "content": str(args or "")})
        amount_match = re.search(
            r"(?:^|\s)(todo|\d{1,3}(?:[.,\s]\d{3})+|\d+)\s*$",
            clean,
            flags=re.IGNORECASE,
        )

        if not target or amount_match is None:
            await self._reply(
                room_id,
                f"Uso: {prefix}quitarbanco <cantidad|todo>. Responde al mensaje de esa persona e indica la cantidad.",
                message,
            )
            return

        amount_text = amount_match.group(1).casefold()
        amount = None if amount_text == "todo" else int(re.sub(r"[.,\s]", "", amount_text))
        if amount is not None and amount <= 0:
            await self._reply(room_id, "La cantidad debe ser mayor que cero.", message)
            return

        operation_id = str(message.get("_stella_event_id") or "").strip() or None
        status, wallet, bank, removed = await asyncio.to_thread(
            self.store.remove_bank_points,
            target[0],
            amount,
            operation_id=operation_id,
        )
        if status == "missing":
            await self._reply(room_id, "Ese usuario no tiene una cuenta bancaria registrada.", message)
        elif status == "empty":
            await self._reply(room_id, f"El banco de {target[1]} ya está vacío. Su cartera conserva {wallet} puntos.", message)
        elif status != "ok":
            await self._reply(room_id, "No pude retirar los puntos del banco; no se modificó el saldo.", message)
        else:
            await self._reply(
                room_id,
                f"🏦 Se retiraron {removed} puntos del banco de {target[1]}.\n"
                f"Banco restante: {bank} · Cartera intacta: {wallet}.",
                message,
            )

    async def _pay(self, room_id, uid, name, args, message):
        target = self._mentioned_user(message)
        clean_args = "".join(
            char for char in str(args or "")
            if unicodedata.category(char) not in {"Cf", "Cc"}
        ).strip()
        amount_match = re.search(
            r"(?:^|\s)(todo|\d{1,3}(?:[.,\s]\d{3})+|\d+)\s*$",
            clean_args,
            re.IGNORECASE,
        )
        prefix = getattr(getattr(self, "settings", None), "command_prefix", "!")
        if not target or amount_match is None:
            await self._reply(
                room_id,
                f"Uso: {prefix}pagar <cantidad|todo>. Responde al mensaje de la persona e indica solo la cantidad.",
                message,
            )
            return
        amount_text = amount_match.group(1).casefold()
        amount = (
            await asyncio.to_thread(self.store.points_balance, uid)
            if amount_text == "todo"
            else int(re.sub(r"[.,\s]", "", amount_text))
        )
        if amount <= 0:
            await self._reply(room_id, "No tienes puntos disponibles para transferir; la cantidad debe ser mayor que cero.", message)
            return
        if target[0] == uid:
            await self._reply(room_id, "No puedes transferirte puntos a ti mismo.", message)
            return
        operation_id = str(message.get("_stella_event_id") or "").strip() or None
        result = await asyncio.to_thread(
            self.store.transfer_points, uid, target[0], amount, operation_id=operation_id
        )
        labels = {
            "ok": f"💸 Transferencia realizada: {amount} puntos para {target[1]}.",
            "missing": "No encontré el perfil de origen o destino. Comprueba que ambas personas tengan perfil.",
            "insufficient": f"No tienes suficientes puntos disponibles. Tu saldo actual es {await asyncio.to_thread(self.store.points_balance, uid)}.",
            "invalid": "La transferencia no es válida. Comprueba la cantidad y el destinatario.",
        }
        if result == "ok":
            balance = await asyncio.to_thread(self.store.points_balance, uid)
            response = labels["ok"] + f"\nTu saldo disponible: {balance} puntos."
            notify = getattr(self.store, "create_notification", None)
            if callable(notify):
                notify(
                    room_id, target[0], "payment", "Recibiste una transferencia",
                    f"{name[:80]} te transfirió {amount} puntos.",
                    dedupe_key=f"payment:{operation_id or time.time_ns()}",
                )
        else:
            response = labels.get(result, "No pude completar la transferencia. No se descontaron puntos.")
        await self._reply(room_id, response, message)

    async def _bank(self, room_id, uid, name, args, message):
        parts = str(args or "").strip().split()
        action = parts[0].casefold() if parts else "estado"
        amount_text = parts[1].casefold() if len(parts) > 1 else "todo"
        amount_match = re.fullmatch(r"(?:\d{1,3}(?:[.,\s]\d{3})+|\d+)", amount_text)
        amount = int(re.sub(r"[.,\s]", "", amount_text)) if amount_match else None
        if action in {"historial", "movimientos", "historia"}:
            raw_limit = parts[1] if len(parts) > 1 else "10"
            if not raw_limit.isdigit() or not 1 <= int(raw_limit) <= 20:
                await self._reply(room_id, "Uso: !banco historial [1-20].", message)
                return
            rows = await asyncio.to_thread(self.store.bank_transactions_for_user, uid, int(raw_limit))
            if not rows:
                await self._reply(room_id, "Todavía no tienes movimientos bancarios registrados.", message)
                return
            lines = [f"📒 HISTORIAL BANCARIO · {name}"]
            for row in rows:
                stamp = time.strftime("%d/%m %H:%M", time.localtime(float(row["created_at"])))
                amount_value = f"{abs(int(row['bank_delta'])):,}".replace(",", ".")
                verb = "Ingreso" if int(row["bank_delta"]) > 0 else "Retiro"
                lines.append(f"• {stamp} · {verb} {amount_value} · {row['summary']}")
            await self._reply(room_id, "\n".join(lines), message)
            return
        if action in {"", "estado", "saldo", "ver"}:
            wallet, bank = await asyncio.gather(
                asyncio.to_thread(self.store.points_balance, uid),
                asyncio.to_thread(self.store.bank_balance, uid),
            )
            await self._reply(
                room_id,
                f"🏦 BANCO DE STELLA · {name}\n"
                f"Disponible: {wallet} puntos\nAhorro: {bank} puntos\n"
                f"Patrimonio total: {wallet + bank} puntos\n"
                f"Usa {getattr(getattr(self, 'settings', None), 'command_prefix', '!')}banco depositar|retirar <cantidad|todo>.",
                message,
            )
            return
        if action not in {"depositar", "deposito", "ingresar", "retirar", "sacar"}:
            await self._reply(room_id, "Uso: !banco [estado|depositar <cantidad|todo>|retirar <cantidad|todo>].", message)
            return
        if len(parts) > 2 or (amount_text != "todo" and amount is None):
            await self._reply(room_id, "Indica una cantidad válida o 'todo'. Ejemplo: !banco depositar 1.000.", message)
            return
        is_deposit = action in {"depositar", "deposito", "ingresar"}
        operation_id = str(message.get("_stella_event_id") or "").strip() or None
        method = self.store.deposit_points if is_deposit else self.store.withdraw_points
        status, wallet, bank = await asyncio.to_thread(
            method, uid, amount, operation_id=operation_id
        )
        if status == "ok":
            verb = "depositaste" if is_deposit else "retiraste"
            await self._reply(
                room_id,
                f"🏦 Operación completada: {verb} {amount if amount is not None else 'todo'} puntos.\n"
                f"Disponible: {wallet} · Banco: {bank} · Total: {wallet + bank}.",
                message,
            )
        elif status == "insufficient":
            label = "disponibles" if is_deposit else "en el banco"
            await self._reply(room_id, f"No tienes suficientes puntos {label}. Disponible: {wallet} · Banco: {bank}.", message)
        elif status == "empty":
            await self._reply(room_id, "No tienes puntos para realizar esta operación.", message)
        elif status == "missing":
            await self._reply(room_id, "Primero necesitas crear tu perfil con !perfil.", message)
        else:
            await self._reply(room_id, "La cantidad debe ser un número positivo.", message)

    async def _gift(self, room_id, uid, name, args, message):
        target = self._mentioned_user({**message, "content": str(args or "")})
        if not target:
            await self._reply(room_id, "Uso: !regalo [mensaje]. Responde al mensaje de la persona a la que quieres enviar el regalo.", message)
            return
        if target[0] == uid:
            await self._reply(room_id, "No puedes enviarte un regalo a ti mismo.", message)
            return
        message_text = str(args or "").strip()
        if message_text.startswith("@"):
            prefix_words = message_text[1:].split()
            for count in range(len(prefix_words), 0, -1):
                label = " ".join(prefix_words[:count])
                matched = self._mentioned_user({
                    **message,
                    "content": "@" + label,
                })
                if matched and matched[0] == target[0]:
                    message_text = " ".join(prefix_words[count:]).strip()
                    break
        message_text = message_text[:160]
        operation_id = str(message.get("_stella_event_id") or "").strip() or None
        status, balance = await asyncio.to_thread(
            self.store.send_gift,
            uid, name, target[0], target[1], message_text,
            operation_id=operation_id,
        )
        if status == "insufficient":
            await self._reply(room_id, "Necesitas 20 puntos disponibles para enviar un regalo.", message)
            return
        if status == "missing":
            await self._reply(room_id, "No pude completar el regalo porque falta el perfil de origen o destino.", message)
            return
        if status != "ok":
            await self._reply(room_id, "No pude completar el regalo; no se modificaron los saldos.", message)
            return
        await self._reply(
            room_id, f"🎁 {name} envió un regalo a {target[1]} (20 puntos). Saldo: {balance}.", message
        )

    async def _wall(self, room_id, uid, name, args, message):
        gifts = self.store.received_gifts(uid)
        if not gifts:
            await self._reply(room_id, "Tu muro todavía no tiene regalos recientes.", message)
            return
        lines = ["🎁 TU MURO · ÚLTIMOS REGALOS"]
        lines.extend(f"• {safe_display_name(gift.get('sender_name'))}: {gift['message'] or 'Te envió un detalle.'}" for gift in gifts)
        await self._reply(room_id, "\n".join(lines), message)

    async def _affinity(self, room_id, uid, name, args, message):
        target = self._mentioned_user({**message, "content": str(args or "")})
        if not target:
            await self._reply(room_id, "Uso: !afinidad. Responde al mensaje de la persona cuya afinidad quieres consultar.", message)
            return
        score = self.store.get_affinity(uid, target[0])
        await self._reply(room_id, f"💞 Afinidad con {target[1]}: {score}/100.", message)

    async def _duel(self, room_id, uid, name, args, message):
        target = self._mentioned_user({**message, "content": str(args or "")})
        if not target or target[0] == uid:
            await self._reply(room_id, "Uso: !duelo. Responde al mensaje de la persona a la que quieres retar.", message)
            return
        left, right = random.randint(1, 100), random.randint(1, 100)
        winner = name if left > right else target[1] if right > left else None
        margin = abs(left - right)
        if winner is None:
            finish = "¡Empate! Nadie pudo imponerse esta vez. 🤝"
        elif margin >= 40:
            finish = f"{winner} arrasó con el duelo. ¡Victoria aplastante! 🏆"
        elif margin >= 15:
            finish = f"{winner} se lleva la victoria con bastante ventaja. ⚔️"
        else:
            finish = f"{winner} ganó por muy poco. ¡Estuvo reñido! 😮"
        await self._reply(
            room_id,
            f"⚔️ DUELO\n{name}: {left}\n{target[1]}: {right}\n{finish}",
            message,
        )
    async def _interaction_help(self, room_id, uid, name, args, message):
        prefix = getattr(self.settings, "command_prefix", "!") or "!"
        lines = [
            "✦ INTERACCIONES SOCIALES ✦",
            f"Afecto: {prefix}abrazo, {prefix}beso, {prefix}acariciar, {prefix}mimar, {prefix}acurrucar, {prefix}tomarmano, {prefix}arropar, {prefix}masajear.",
            f"Apoyo: {prefix}consolar, {prefix}escuchar, {prefix}animar, {prefix}apoyar, {prefix}ayudar, {prefix}proteger, {prefix}rescatar, {prefix}curar.",
            f"Juego: {prefix}patada, {prefix}golpe, {prefix}cachetada, {prefix}morder, {prefix}empujar, {prefix}despeinar, {prefix}cosquillas, {prefix}asustar, {prefix}bromear.",
            f"Sociales: {prefix}saludar, {prefix}recibir, {prefix}despedir, {prefix}pasear, {prefix}bailar, {prefix}chocar, {prefix}invitar, {prefix}compartir, {prefix}regalar.",
            f"Creativas: {prefix}cantar, {prefix}cocinar, {prefix}dedicar, {prefix}sorprender, {prefix}brindar, {prefix}aplaudir, {prefix}sonreir, {prefix}guinar, {prefix}peinar.",
            f"Gestos: {prefix}agradecer, {prefix}disculparse, {prefix}felicitar, {prefix}admirar, {prefix}reganar, {prefix}mirar, {prefix}ignorar, {prefix}dormir, {prefix}cargar.",
            f"Uso: {prefix}abrazo. Responde al mensaje de la persona con la que quieres interactuar.",
        ]
        await self._reply(room_id, chr(10).join(lines), message)

    async def _social_action(self, room_id, uid, name, args, message):
        action = str(message.get("_stella_social_action") or "").casefold()
        action = SOCIAL_ACTION_COMMANDS.get(action, action)
        name = safe_display_name(name)
        mentioned = self._mentioned_user({**message, "content": str(args or "")})
        if mentioned:
            mentioned = (str(mentioned[0]), safe_display_name(mentioned[1]))
        if not mentioned or mentioned[0] == uid:
            # Never silently discard a social action. Do not guess an account
            # from a display label: report whether the reply target or the
            # explicit Anarchy mention could not be verified.
            reply_context = bool(
                message.get("_stella_reply_target_unresolved")
                or mention_system.reply_reference_objects(message)
                or mention_system.reply_message_ids(message)
                or any(
                    _normalized_payload_key(key) in _REPLY_METADATA_KEYS
                    for key in message
                )
            )
            recipient_text = str(
                message.get("_stella_recipient_text")
                if "_stella_recipient_text" in message else args or ""
            )
            visible_labels = mention_system.visible_mention_labels(recipient_text)
            has_native_mentions = self._has_other_user_mention_payload(message, uid)
            if visible_labels or has_native_mentions:
                response = (
                    "No pude verificar la identidad de esa mención. "
                    "Vuelve a seleccionar a la persona desde las sugerencias de Anarchy "
                    "o responde directamente a uno de sus mensajes."
                )
            elif reply_context:
                response = (
                    "No pude recuperar a quién pertenece el mensaje original. "
                    "Responde directamente a un mensaje reciente de esa persona y vuelve a intentarlo."
                )
            else:
                command_name = str(
                    message.get("_stella_command")
                    or message.get("_stella_social_action")
                    or action
                )
                prefix = getattr(getattr(self, "settings", None), "command_prefix", "!")
                response = (
                    f"Uso: {prefix}{command_name}. "
                    "Responde al mensaje de esa persona o selecciónala en las sugerencias "
                    "de menciones de Anarchy."
                )
            await self._reply(room_id, response, message)
            return
        target = "@" + mentioned[1]
        responses = {
            "abrazo": (
                "✨ {name} rodea a {target} con un abrazo cálido.",
                "🫂 {name} se acerca y envuelve a {target} en un abrazo.",
                "✨ {name} estrecha a {target} entre sus brazos para transmitirle un poco de calma.",
                "🫂 {name} le ofrece a {target} un abrazo de esos que reconfortan.",
            ),
            "beso": (
                "💗 {name} deja un beso cariñoso a {target}.",
                "😘 {name} se acerca y le da un beso a {target}.",
                "💞 {name} sorprende a {target} con un beso lleno de cariño.",
            ),
            "patada": (
                "🥾 {name} lanza una patada en dirección a {target}, en tono de juego.",
                "💨 {name} intenta alcanzar a {target} con una patada rápida.",
                "🥾 {name} amaga una patada hacia {target} y se aparta.",
            ),
            "golpe": (
                "👊 {name} lanza un golpe de broma hacia {target}.",
                "💥 {name} intenta darle un golpe a {target}, sin demasiada puntería.",
                "🥊 {name} hace un movimiento de combate y apunta hacia {target}.",
            ),
            "cachetada": (
                "✋ {name} le da una cachetada teatral a {target}.",
                "💢 {name} levanta la mano y le suelta una cachetada a {target}.",
                "✋ {name} le dedica a {target} una cachetada digna de telenovela.",
            ),
            "acariciar": (
                "🌷 {name} acaricia suavemente a {target}.",
                "🐾 {name} pasa una mano con cuidado por el cabello de {target}.",
                "✨ {name} le ofrece a {target} una caricia tranquila y reconfortante.",
            ),
            "mimar": (
                "💕 {name} llena de atenciones a {target}.",
                "🧸 {name} decide consentir un poco a {target}.",
                "🌸 {name} se toma un momento para mimar a {target}.",
            ),
            "morder": (
                "🦷 {name} intenta darle un mordisco juguetón a {target}.",
                "🐺 {name} se acerca y amaga con morder a {target}.",
                "😼 {name} le lanza a {target} un mordisco de broma.",
            ),
            "lamer": (
                "😛 {name} le da un lametón juguetón en la mejilla a {target}.",
                "🐶 {name} sorprende a {target} con un lametón de broma.",
                "✨ {name} se acerca y le deja a {target} un pequeño lametón, solo por molestar.",
            ),
            "nalgada": (
                "🙈 {name} le da una nalgada juguetona a {target}.",
                "💥 {name} sorprende a {target} con una nalgada de broma.",
                "😼 {name} le dedica a {target} una nalgada teatral, como en una comedia.",
            ),
            "consolar": (
                "🤍 {name} se queda junto a {target} y le ofrece apoyo.",
                "🫂 {name} escucha a {target} y trata de darle un poco de tranquilidad.",
                "🌧️ {name} acompaña a {target}; no tiene que pasar el momento a solas.",
                "🤍 {name} le recuerda a {target} que puede contar con compañía.",
            ),
            "felicitar": (
                "🎉 {name} celebra el logro de {target} con entusiasmo.",
                "🏆 {name} reconoce el esfuerzo de {target} y le dedica una felicitación.",
                "✨ {name} aplaude a {target}: ¡bien hecho!",
            ),
            "saludar": (
                "👋 {name} saluda alegremente a {target}.",
                "✨ {name} se acerca para darle la bienvenida a {target}.",
                "🙌 {name} levanta la mano y le dedica un saludo a {target}.",
            ),
            "proteger": (
                "🛡️ {name} se coloca delante de {target} para cubrirle el paso.",
                "⚔️ {name} toma posición junto a {target} y permanece alerta.",
                "🛡️ {name} acompaña a {target} y no le deja enfrentarse a todo sin apoyo.",
            ),
            "bailar": (
                "💃 {name} invita a {target} a bailar al ritmo de la música.",
                "🎶 {name} toma la iniciativa y propone un baile a {target}.",
                "✨ {name} se mueve al compás e invita a {target} a seguirle.",
            ),
            "cosquillas": (
                "🤣 {name} sorprende a {target} con una ronda de cosquillas.",
                "😆 {name} intenta hacer reír a {target} con unas cosquillas.",
                "✨ {name} se acerca por sorpresa y le hace cosquillas a {target}.",
            ),
            "chocar": (
                "🙌 {name} levanta la mano para chocar los cinco con {target}.",
                "✋ {name} busca la palma de {target} para celebrar.",
                "🔥 {name} y {target} sellan el momento con un choque de manos.",
            ),
            "ayudar": (
                "🤝 {name} se ofrece a echarle una mano a {target}.",
                "🧰 {name} se pone a disposición de {target} para resolverlo en equipo.",
                "✨ {name} se acerca para ayudar a {target} con lo que haga falta.",
            ),
            "regalar": (
                "🎁 {name} prepara un pequeño detalle para {target}.",
                "💝 {name} sorprende a {target} con un regalo especial.",
                "🌷 {name} le entrega a {target} un obsequio con cariño.",
            ),
            "acompanar": (
                "🌙 {name} camina junto a {target} para hacerle compañía.",
                "🤍 {name} decide acompañar a {target} durante el trayecto.",
                "✨ {name} permanece al lado de {target} para que no vaya en soledad.",
            ),
            "asustar": (
                "👻 {name} aparece de repente e intenta asustar a {target}.",
                "😈 {name} prepara un susto inesperado para {target}.",
                "🎃 {name} sale de detrás de una esquina para sorprender a {target}.",
            ),
            "curar": (
                "🩹 {name} atiende a {target} y procura que se encuentre mejor.",
                "🌿 {name} prepara lo necesario para cuidar de {target}.",
                "✨ {name} revisa cómo está {target} y le brinda primeros cuidados.",
            ),
            "cargar": (
                "💪 {name} levanta con cuidado a {target}.",
                "🫶 {name} ofrece cargar a {target} para ayudarle a avanzar.",
                "✨ {name} toma a {target} en brazos con toda la precaución posible.",
            ),
            "empujar": (
                "💨 {name} da un empujón juguetón a {target}.",
                "🫳 {name} empuja suavemente a {target} para llamar su atención.",
                "😼 {name} le da a {target} un pequeño empujón de broma.",
            ),
            "reganar": (
                "☝️ {name} llama la atención de {target} con un gesto serio.",
                "📢 {name} le da a {target} un pequeño sermón.",
                "😤 {name} cruza los brazos y reprende a {target}.",
            ),
            "admirar": (
                "✨ {name} contempla a {target} con auténtica admiración.",
                "🌟 {name} destaca una cualidad de {target} que le parece admirable.",
                "💫 {name} observa a {target} y no oculta su admiración.",
            ),
            "apoyar": (
                "🤍 {name} le hace saber a {target} que cuenta con su apoyo.",
                "🫂 {name} se mantiene al lado de {target} y le anima a seguir.",
                "🌱 {name} ofrece a {target} una mano amiga y palabras de ánimo.",
            ),
            "dormir": (
                "🌙 {name} se queda cerca de {target} hasta que pueda descansar.",
                "💤 {name} acompaña a {target} en un momento tranquilo de descanso.",
                "🧸 {name} prepara un lugar cómodo para que {target} pueda dormir.",
            ),
            "ignorar": (
                "🚶 {name} decide no responder a {target} y sigue con lo suyo.",
                "🙄 {name} mira hacia otro lado y deja a {target} sin respuesta.",
                "🌫️ {name} continúa a lo suyo, como si no hubiera notado a {target}.",
            ),
            "mirar": (
                "👀 {name} se queda observando a {target} con curiosidad.",
                "✨ {name} dirige su atención hacia {target}.",
                "🔎 {name} mira a {target} con detenimiento, intentando entender qué ocurre.",
            ),
            "invitar": (
                "🎟️ {name} invita a {target} a pasar un buen rato.",
                "🥳 {name} propone a {target} hacer algo en compañía.",
                "🌟 {name} se acerca a {target} con una invitación especial.",
            ),
            "tomarmano": (
                "🤝 {name} extiende la mano y toma suavemente la de {target}.",
                "🫶 {name} entrelaza sus dedos con los de {target}.",
                "✨ {name} ofrece su mano a {target} para acompañarle.",
            ),
            "pasear": (
                "🌿 {name} invita a {target} a dar un paseo tranquilo.",
                "🚶 {name} comienza a caminar junto a {target}, sin prisa.",
                "🌤️ {name} propone a {target} salir a despejarse un rato.",
            ),
            "escuchar": (
                "🎧 {name} presta toda su atención a {target} y le escucha.",
                "🤍 {name} deja lo que está haciendo para escuchar a {target}.",
                "🫂 {name} le da espacio a {target} para hablar sin interrupciones.",
            ),
            "animar": (
                "🌟 {name} anima a {target} a no rendirse.",
                "💪 {name} recuerda a {target} todo lo que ya ha superado.",
                "✨ {name} le dedica unas palabras de ánimo a {target}.",
            ),
            "agradecer": (
                "💐 {name} le da las gracias a {target} por el gesto.",
                "🤍 {name} expresa a {target} lo mucho que aprecia su ayuda.",
                "✨ {name} mira a {target} con gratitud y le dedica una sonrisa.",
            ),
            "disculparse": (
                "🕊️ {name} se acerca a {target} y le ofrece una disculpa sincera.",
                "🤍 {name} reconoce su error y le pide disculpas a {target}.",
                "🌿 {name} intenta arreglar las cosas y se disculpa con {target}.",
            ),
            "aplaudir": (
                "👏 {name} aplaude con entusiasmo a {target}.",
                "🏅 {name} reconoce el esfuerzo de {target} con un aplauso.",
                "✨ {name} dedica una ronda de aplausos a {target}.",
            ),
            "sonreir": (
                "😊 {name} le dedica una sonrisa cálida a {target}.",
                "🌸 {name} sonríe al encontrarse con {target}.",
                "✨ {name} esboza una sonrisa cómplice para {target}.",
            ),
            "guinar": (
                "😉 {name} le guiña un ojo a {target}.",
                "😼 {name} acompaña su saludo con un guiño dirigido a {target}.",
                "✨ {name} mira a {target} y le dedica un guiño amistoso.",
            ),
            "cantar": (
                "🎶 {name} canta una pequeña melodía para {target}.",
                "🎤 {name} improvisa una canción y se la dedica a {target}.",
                "🌙 {name} entona una melodía suave para {target}.",
            ),
            "cocinar": (
                "🍲 {name} prepara algo rico para compartir con {target}.",
                "🥣 {name} se pone a cocinar y reserva una porción para {target}.",
                "👩‍🍳 {name} prepara con cuidado un plato para {target}.",
            ),
            "compartir": (
                "🍰 {name} comparte un pequeño detalle con {target}.",
                "🤝 {name} ofrece a {target} compartir lo que tiene.",
                "✨ {name} acerca algo para disfrutarlo en compañía de {target}.",
            ),
            "arropar": (
                "🧣 {name} coloca una manta sobre los hombros de {target}.",
                "🌙 {name} arropa a {target} para que esté más cómodo.",
                "🧸 {name} acomoda la manta y procura que {target} no pase frío.",
            ),
            "peinar": (
                "💇 {name} acomoda con cuidado el cabello de {target}.",
                "🌷 {name} peina suavemente a {target}.",
                "✨ {name} arregla un mechón rebelde del cabello de {target}.",
            ),
            "sorprender": (
                "🎉 {name} prepara una sorpresa para {target}.",
                "🎁 {name} aparece con un detalle inesperado para {target}.",
                "✨ {name} organiza algo especial para tomar desprevenido a {target}.",
            ),
            "brindar": (
                "🥂 {name} levanta su copa y brinda junto a {target}.",
                "🍹 {name} propone a {target} un brindis por el momento.",
                "✨ {name} celebra el momento con un brindis compartido con {target}.",
            ),
            "dedicar": (
                "💌 {name} dedica unas palabras especiales a {target}.",
                "🎵 {name} le dedica a {target} algo que le recuerda a esa persona.",
                "🌹 {name} reserva un pequeño gesto especial para {target}.",
            ),
            "rescatar": (
                "🛟 {name} acude rápidamente para ayudar a {target}.",
                "⚔️ {name} llega justo a tiempo para sacar a {target} del apuro.",
                "🤝 {name} ayuda a {target} a ponerse a salvo.",
            ),
            "bromear": (
                "😄 {name} intenta sacarle una risa a {target} con una broma.",
                "🤭 {name} le juega una pequeña broma a {target}.",
                "😼 {name} suelta un comentario juguetón para hacer reír a {target}.",
            ),
            "masajear": (
                "💆 {name} ofrece a {target} un masaje relajante en los hombros.",
                "🌿 {name} masajea suavemente los hombros de {target}.",
                "🫶 {name} intenta aliviar la tensión de {target} con un masaje.",
            ),
            "acurrucar": (
                "🧸 {name} se acurruca junto a {target} para compartir calor.",
                "🤍 {name} invita a {target} a acomodarse a su lado.",
                "🌙 {name} se acomoda junto a {target} en un abrazo acogedor.",
            ),
            "despeinar": (
                "😼 {name} despeina juguetonamente a {target}.",
                "🌪️ {name} revuelve con cuidado el cabello de {target}.",
                "😂 {name} le deja a {target} el cabello hecho un pequeño desastre.",
            ),
            "despedir": (
                "👋 {name} se despide de {target} con una sonrisa.",
                "🌙 {name} desea a {target} un buen camino y le dice hasta pronto.",
                "🤍 {name} le dedica una despedida afectuosa a {target}.",
            ),
            "recibir": (
                "🌟 {name} recibe a {target} con una cálida bienvenida.",
                "👋 {name} se acerca para darle la bienvenida a {target}.",
                "🎉 {name} celebra la llegada de {target}.",
            ),
        }
        variants = responses.get(
            action,
            ("✨ {name} comparte un momento con {target}.",),
        )

        # Prevent the same member from receiving the exact same phrase twice
        # in a row for one action, while keeping the selection process-local.
        recent = getattr(self, "_social_recent_responses", None)
        if not isinstance(recent, dict):
            recent = {}
            self._social_recent_responses = recent
        response_key = (str(room_id), str(uid), action)
        previous = recent.get(response_key)
        available = [variant for variant in variants if variant != previous] or list(variants)
        selected = random.choice(available)
        recent[response_key] = selected
        if len(recent) > 500:
            recent.pop(next(iter(recent)))

        # The recipient was resolved once from Anarchy's UID metadata or a
        # verified reply; all social variants use that same account identity.
        rendered = selected.format(name=name, target=target)

        if action in CONSENT_REQUIRED_SOCIAL_ACTIONS:
            # The shared guard above guarantees a verified recipient before
            # any consent request can be created.
            target_uid, target_name = mentioned
            target_label = "@" + target_name
            rendered = selected.format(name=name, target=target_label)

            # The owner may bypass the consent prompt for these configured
            # social actions. Authorization is based only on the real Anarchy
            # UID stored in SINNER_UID, never on the displayed nickname.
            if self._is_owner(uid):
                await self._reply(room_id, rendered, message)
                return

            reply_id = message.get("messageId") or message.get("id")
            buttons = [
                {"id": "social_accept", "label": "ACEPTAR"},
                {"id": "social_reject", "label": "RECHAZAR"},
            ]
            sent_id = await self.platform.send_message(
                str(room_id),
                format_stella_text(
                    f"💌 {name} quiere realizar la interacción «{action.replace('_', ' ')}» contigo. "
                    "¿Aceptas?"
                ),
                reply_id=str(reply_id) if reply_id else None,
                buttons=buttons,
                return_message_id=True,
            )
            if not sent_id:
                await self._reply(
                    room_id,
                    "No pude publicar la solicitud de interacción. Inténtalo de nuevo.",
                    message,
                )
                return
            now = time.monotonic()
            sessions = getattr(self, "_social_interactions", None)
            if not isinstance(sessions, dict):
                sessions = {}
                self._social_interactions = sessions
            for key, session in list(sessions.items()):
                if session.get("expires_at", 0) <= now:
                    sessions.pop(key, None)
            while len(sessions) >= MAX_PENDING_SOCIAL_INTERACTIONS:
                oldest_key = min(
                    sessions,
                    key=lambda key: sessions[key].get("created_at", 0),
                )
                sessions.pop(oldest_key, None)
            sessions[(str(room_id), str(sent_id))] = {
                "target_uid": str(target_uid),
                "target_name": str(target_name),
                "sender_uid": str(uid),
                "sender_name": str(name),
                "action": action,
                "response": rendered,
                "created_at": now,
                "expires_at": now + SOCIAL_INTERACTION_TTL_SECONDS,
            }
            return

        if action in SOCIAL_COUNTER_ACTIONS:
            # The shared guard above guarantees a verified recipient before
            # any counterattack button or interaction can be created.
            target_uid, target_name = mentioned
            source_id = message.get("messageId") or message.get("id")
            counter_label = "DEVOLVER NALGADA" if action == "nalgada" else "DEVOLVER GOLPE"
            buttons = [
                {"id": "social_counter", "label": counter_label}
            ]
            sent_id = await self.platform.send_message(
                str(room_id),
                rendered,
                reply_id=str(source_id) if source_id else None,
                buttons=buttons,
                return_message_id=True,
            )
            if not sent_id:
                await self._reply(room_id, rendered, message)
                return
            now = time.monotonic()
            sessions = getattr(self, "_social_counter_interactions", None)
            if not isinstance(sessions, dict):
                sessions = {}
                self._social_counter_interactions = sessions
            while len(sessions) >= MAX_PENDING_SOCIAL_INTERACTIONS:
                oldest_key = min(sessions, key=lambda item: sessions[item].get("created_at", 0))
                sessions.pop(oldest_key, None)
            sessions[(str(room_id), str(sent_id))] = {
                "target_uid": str(target_uid),
                "target_name": str(target_name),
                "sender_uid": str(uid),
                "sender_name": str(name),
                "action": action,
                "created_at": now,
                "expires_at": now + SOCIAL_INTERACTION_TTL_SECONDS,
            }
            return

        if mentioned and mentioned[0] != uid:
            add_affinity = getattr(getattr(self, "store", None), "add_affinity", None)
            if callable(add_affinity):
                add_affinity(uid, mentioned[0], 1)
        await self._reply(room_id, rendered, message)

    async def _handle_social_interaction(self, room_id: str, event: dict[str, Any]) -> bool:
        """Handle consent buttons; only the addressed member may decide."""
        message_id = str(event.get("messageId") or event.get("message_id") or "").strip()
        button_id = str(event.get("buttonId") or event.get("button_id") or "").strip()
        if not message_id:
            return False

        key = (str(room_id), message_id)
        if button_id == "social_counter":
            counter_sessions = getattr(self, "_social_counter_interactions", None)
            counter = counter_sessions.get(key) if isinstance(counter_sessions, dict) else None
            if not isinstance(counter, dict):
                return False
            if counter.get("expires_at", 0) <= time.monotonic():
                counter_sessions.pop(key, None)
                editor = getattr(self.platform, "edit_message", None)
                if callable(editor):
                    await editor(str(room_id), message_id, remove_buttons=True)
                return True
            actor = self._interaction_actor_identity(event)
            actor_uid = str(actor.get("uid") or "").strip() if actor else ""
            if actor_uid != str(counter.get("target_uid") or ""):
                audit_event("chat.social_counter.unauthorized", room_id=str(room_id), message_id=message_id, actor_uid=actor_uid or None)
                return True
            counter_sessions.pop(key, None)
            editor = getattr(self.platform, "edit_message", None)
            if callable(editor):
                await editor(str(room_id), message_id, remove_buttons=True)
            counter_target = safe_display_name(
                counter.get("target_name"), fallback="La persona destinataria"
            )
            counter_sender = safe_display_name(
                counter.get("sender_name"), fallback="quien inició la interacción"
            )
            counter_verbs = {
                "golpe": "devuelve el golpe",
                "patada": "devuelve la patada",
                "cachetada": "devuelve la cachetada",
                "nalgada": "devuelve la nalgada",
            }
            counter_verb = counter_verbs.get(
                str(counter.get("action") or ""), "devuelve el golpe"
            )
            counter_text = f"🥊 @{counter_target} {counter_verb} a @{counter_sender}."
            await self.platform.send_message(str(room_id), format_stella_text(counter_text), reply_id=message_id)
            audit_event("chat.social_counter.used", room_id=str(room_id), message_id=message_id, actor_uid=actor_uid)
            return True
        if button_id not in {"social_accept", "social_reject"}:
            return False

        sessions = getattr(self, "_social_interactions", None)
        session = sessions.get(key) if isinstance(sessions, dict) else None
        if not isinstance(session, dict):
            return False

        now = time.monotonic()
        if session.get("expires_at", 0) <= now:
            sessions.pop(key, None)
            editor = getattr(self.platform, "edit_message", None)
            if callable(editor):
                await editor(str(room_id), message_id, remove_buttons=True)
            return True

        actor = self._interaction_actor_identity(event)
        actor_uid = str(actor.get("uid") or "").strip() if actor else ""
        if not actor_uid or actor_uid != str(session.get("target_uid") or ""):
            audit_event(
                "chat.social_interaction.unauthorized",
                room_id=str(room_id),
                message_id=message_id,
                actor_uid=actor_uid or None,
            )
            return True

        # Consume before network operations so duplicate webhooks cannot decide twice.
        sessions.pop(key, None)
        editor = getattr(self.platform, "edit_message", None)
        if callable(editor):
            await editor(str(room_id), message_id, remove_buttons=True)

        accepted = button_id == "social_accept"
        if accepted:
            result_text = str(session.get("response") or "La interacción fue aceptada.")
            sender_uid = str(session.get("sender_uid") or "")
            if sender_uid and sender_uid != actor_uid:
                self.store.add_affinity(sender_uid, actor_uid, 1)
        else:
            target_name = safe_display_name(
                session.get("target_name"), fallback="La persona destinataria"
            )
            sender_name = safe_display_name(
                session.get("sender_name"), fallback="otra persona"
            )
            result_text = (
                f"🙅 @{target_name} "
                f"rechazó la interacción de {sender_name}."
            )
        await self.platform.send_message(
            str(room_id),
            format_stella_text(result_text),
            reply_id=message_id,
        )
        audit_event(
            "chat.social_interaction.decided",
            room_id=str(room_id),
            message_id=message_id,
            accepted=accepted,
            actor_uid=actor_uid,
        )
        return True

    async def _roast(self, room_id, uid, name, args, message):
        resolved = self._mentioned_user({**message, "content": str(args or "")})
        if not resolved or resolved[0] == uid:
            await self._reply(
                room_id,
                f"Uso: {self.settings.command_prefix}roast. Responde al mensaje de la persona a la que quieres dirigir la broma.",
                message,
            )
            return
        target = "@" + resolved[1]
        lines = [
            "tienes tanta suerte que hasta el azar te deja en visto.",
            "tu sentido de orientación necesita un mapa para encontrar el botón de salir.",
            "eres capaz de perder una discusión contra el autocorrector.",
            "tu Wi-Fi tiene más estabilidad que tus planes.",
        ]
        await self._reply(room_id, f"🔥 {target}, {random.choice(lines)}", message)

    async def _ship(self, room_id, uid, name, args, message):
        """Calculate a stable ship score using only Anarchy account UIDs."""
        prefix = getattr(self.settings, "command_prefix", "!")
        targets = self._mention_targets(message, uid)
        sender = {"uid": str(uid), "name": str(name or uid or "Usuario")[:80]}

        if len(targets) == 1:
            pair = [sender, targets[0]]
        elif len(targets) == 2:
            pair = targets
        else:
            await self._reply(
                room_id,
                f"Uso: {prefix}ship @persona o {prefix}ship @persona1 + @persona2. También puedes responder al mensaje de una persona.",
                message,
            )
            return

        first, second = pair
        if first["uid"] == second["uid"]:
            await self._reply(
                room_id,
                "Necesito dos personas distintas para calcular el ship. 💞",
                message,
            )
            return

        identity_keys = [
            "uid:" + str(first["uid"]),
            "uid:" + str(second["uid"]),
        ]
        stable_pair = "|".join(sorted(identity_keys, key=str.casefold))
        digest = hashlib.sha256(
            ("stella-ship-v2|" + stable_pair).casefold().encode("utf-8")
        ).digest()
        score = int.from_bytes(digest[:4], "big") % 101
        await self._reply(
            room_id,
            ship_verdict(score, first["name"], second["name"]),
            message,
        )

    async def _choose(self, room_id, uid, name, args, message):
        options = [item.strip() for item in args.split("|") if item.strip()]
        if len(options) < 2:
            options = [item.strip() for item in args.split(",") if item.strip()]
        if len(options) < 2:
            await self._reply(room_id, "Uso: !elige opción 1 | opción 2 | opción 3", message)
            return
        await self._reply(room_id, f"🎯 Elijo: {random.choice(options[:20])}", message)

    async def _truth(self, room_id, uid, name, args, message):
        prompts = [
            "¿Qué pequeño detalle puede mejorar tu día?",
            "¿Qué habilidad te gustaría aprender y por qué?",
            "¿Qué canción nunca te cansas de escuchar?",
            "¿Qué decisión te enseñó algo importante?",
            "¿Qué lugar te gustaría conocer?",
        ]
        await self._reply(room_id, "💬 " + random.choice(prompts), message)

    async def _eight_ball(self, room_id, uid, name, args, message):
        if not args.strip():
            await self._reply(room_id, "Uso: !8ball <pregunta>", message)
            return
        answers = ["Sí, parece probable.", "No lo veo claro.", "Las señales apuntan a que sí.", "Mejor espera un poco.", "No cuentes con ello.", "Todo indica que puede funcionar."]
        await self._reply(room_id, "🎱 " + random.choice(answers), message)

    async def _joke(self, room_id, uid, name, args, message):
        jokes = [
            "—¿Qué hace una abeja en el gimnasio? —¡Zum-ba!",
            "—¿Cuál es el colmo de un electricista? —No encontrar su corriente de trabajo.",
            "—¿Qué le dijo un bit al otro? —Nos vemos en el bus.",
            "—¿Por qué el libro de matemáticas estaba triste? —Porque tenía demasiados problemas.",
        ]
        await self._reply(room_id, random.choice(jokes), message)

    async def _challenge(self, room_id, uid, name, args, message):
        challenges = [
            "Escribe una historia usando solo cinco palabras.",
            "Recomienda una canción que represente tu semana.",
            "Describe tu personaje favorito sin decir su nombre.",
            "Menciona tres cosas que te gustaría aprender.",
        ]
        await self._reply(room_id, "🎯 Reto: " + random.choice(challenges), message)

    async def _trivia(self, room_id, uid, name, args, message):
        now = time.monotonic()
        questions = [
            ("¿Cuántos lados tiene un hexágono?", ["5", "6", "7", "8"], 1),
            ("¿Qué planeta es conocido como el planeta rojo?", ["Venus", "Marte", "Júpiter", "Mercurio"], 1),
            ("¿Cuánto es 9 × 7?", ["56", "62", "63", "72"], 2),
            ("¿Cuál es el océano más grande?", ["Atlántico", "Índico", "Ártico", "Pacífico"], 3),
        ]
        question = random.choice(questions)
        self._game_sessions[room_id] = {"kind": "trivia", "expires": now + 900, "answer": question[2]}
        options = "\n".join(f"{i+1}. {value}" for i, value in enumerate(question[1]))
        await self._reply(room_id, f"🧠 TRIVIA\n{question[0]}\n{options}\nResponde con !responder <1-4>. Tienes 15 minutos.", message)

    async def _trivia_answer(self, room_id, uid, name, args, message):
        game = self._game_sessions.get(room_id)
        if not game or game.get("kind") != "trivia" or game.get("expires", 0) < time.monotonic():
            self._game_sessions.pop(room_id, None)
            await self._reply(room_id, "No hay una trivia activa. Inicia una con !trivia.", message)
            return
        try:
            selected = int(args.strip())
        except ValueError:
            await self._reply(room_id, "Responde con el número de la opción: del 1 al 4.", message)
            return
        if not 1 <= selected <= 4:
            await self._reply(room_id, "Esa opción no existe. Elige un número del 1 al 4.", message)
            return
        answer = selected - 1
        if answer == game["answer"]:
            await self._reply(room_id, f"✅ ¡Correcto, {name}!", message)
            self._game_sessions.pop(room_id, None)
        else:
            await self._reply(room_id, "❌ Esa no es la respuesta. Puedes intentarlo otra vez.", message)

    async def _guess(self, room_id, uid, name, args, message):
        self._game_sessions[room_id] = {"kind": "guess", "expires": time.monotonic() + 900, "answer": random.randint(1, 20), "attempts": 0}
        await self._reply(room_id, "🔢 He pensado un número del 1 al 20. Tienes seis intentos: !intento <número>.", message)

    async def _guess_attempt(self, room_id, uid, name, args, message):
        game = self._game_sessions.get(room_id)
        if not game or game.get("kind") != "guess" or game.get("expires", 0) < time.monotonic():
            self._game_sessions.pop(room_id, None)
            await self._reply(room_id, "No hay una adivinanza activa. Inicia una con !adivina.", message)
            return
        try:
            value = int(args.strip())
        except ValueError:
            await self._reply(room_id, "Indica un número entero del 1 al 20.", message)
            return
        if not 1 <= value <= 20:
            await self._reply(room_id, "El número debe estar entre 1 y 20. Ese intento no cuenta.", message)
            return
        game["attempts"] += 1
        if value == game["answer"]:
            await self._reply(room_id, f"🎉 ¡Correcto, {name}! Encontraste el número en {game['attempts']} intentos.", message)
            self._game_sessions.pop(room_id, None)
        elif game["attempts"] >= 6:
            await self._reply(room_id, f"Se acabaron los intentos. El número era {game['answer']}.", message)
            self._game_sessions.pop(room_id, None)
        else:
            hint = "mayor" if value < game["answer"] else "menor"
            await self._reply(room_id, f"Prueba otra vez: el número es {hint}. Intentos: {game['attempts']}/6.", message)

    async def _help_command(self, room_id, uid, name, args, message):
        prefix = self.settings.command_prefix
        topic = args.strip().casefold()
        if topic in {"admin", "administracion", "administración", "moderacion", "moderación"}:
            if not self._is_admin(uid):
                await self._reply(room_id, "La sección administrativa solo está disponible para UIDs autorizados.", message)
                return
            await self._reply(room_id, build_admin_commands_help_text(prefix), message)
            return
        if args.strip():
            text = build_commands_help_text(prefix)
            await self._reply(
                room_id,
                filter_commands_help_text(text, args),
                message,
            )
            return
        blocks = build_commands_help_blocks(prefix)
        await self._reply(room_id, blocks[0], message)
        for block in blocks[1:]:
            await self.platform.send_message(room_id, format_stella_text(block)[:1800])
        # The public six-page guide stays public; only an authorized operator
        # receives the additional administration catalogue.
        if self._is_admin(uid):
            await self.platform.send_message(
                room_id, format_stella_text(build_admin_commands_help_text(prefix))[:1800]
            )

    async def _ping(self, room_id, uid, name, args, message):
        await self._reply(room_id, "Pong. Stella está activa.", message)

    async def _uid(self, room_id, uid, name, args, message):
        await self._reply(room_id, f"Tu UID de Anarchy es: {uid}", message)

    async def _bot_id(self, room_id, uid, name, args, message):
        if not self._is_admin(uid):
            await self._reply(room_id, "Solo un administrador puede consultar la identidad técnica del bot.", message)
            return
        identity = await self.platform.get_bot_identity()
        if not identity:
            await self._reply(room_id, "No pude verificar la identidad de Stella con Anarchy. Revisa el token y los permisos de la API.", message)
            return
        bot_id = str(identity.get("botId") or identity.get("bot_id") or identity.get("id") or "").strip()
        account_uid = str(identity.get("uid") or "").strip()
        if not bot_id:
            await self._reply(room_id, "Anarchy autenticó el token, pero no devolvió botId. No usaré el UID de cuenta como sustituto.", message)
            return
        response = f"ID de bot de Stella: {bot_id}"
        if account_uid:
            response += f"\nUID de cuenta asociado: {account_uid}"
        thread_ids = identity.get("threadIds") or identity.get("thread_ids")
        if isinstance(thread_ids, list) and thread_ids:
            response += "\nSalas vinculadas: " + ", ".join(str(item) for item in thread_ids[:20])
        await self._reply(room_id, response, message)

    async def _consciousness_status(self, room_id, uid, name, args, message):
        consciousness = getattr(self, "consciousness", None)
        if consciousness is None:
            await self._reply(room_id, "Mi estado interno no está disponible en este momento.", message)
            return
        await self._reply(room_id, consciousness.status(room_id), message)

    async def _status(self, room_id, uid, name, args, message):
        if not self._is_admin(uid):
            await self._reply(room_id, "No tienes permiso para consultar el estado administrativo.", message)
            return
        await self._reply(
            room_id,
            "Stella está operativa. Moderación: 90 días; actividad: 7 días; encuestas y eventos: 30 días tras su creación o fecha.",
            message,
        )

    async def _delete_own_messages(self, room_id, uid, name, args, message):
        if not self._is_admin(uid):
            await self._reply(room_id, "Solo el equipo administrativo puede eliminar los mensajes propios de Stella.", message)
            return
        clients = []
        for client in (self.platform, self.voice_platform):
            if client not in clients:
                clients.append(client)
        totals = {"attempted": 0, "deleted": 0, "failed": 0}
        for client in clients:
            result = await client.delete_tracked_messages(room_id)
            for key in totals:
                totals[key] += int(result.get(key, 0))
        await self._reply(
            room_id,
            "🧹 LIMPIEZA DE MENSAJES PROPIOS\n"
            f"Identificados: {totals['attempted']} · eliminados: {totals['deleted']} · pendientes por error: {totals['failed']}\n"
            "Solo se usan IDs confirmados por Anarchy y conservados temporalmente en memoria; no se guardan textos ni se eliminan mensajes ajenos.",
            message,
        )

    async def _random(self, room_id, uid, name, args, message):
        mode = args.casefold().strip()
        if mode in {"dado", "dice"}:
            result, label = str(random.randint(1, 6)), "🎲"
        elif mode in {"moneda", "coin"}:
            result, label = random.choice(["cara", "cruz"]), "🪙"
        else:
            values = re.findall(r"-?\d+", mode)
            if len(values) != 2:
                await self._reply(room_id, f"Uso: {self.settings.command_prefix}azar <mín> <máx>, dado o moneda.", message)
                return
            low, high = map(int, values)
            if low > high or high - low > 1_000_000_000:
                await self._reply(room_id, "Indica un rango válido de hasta mil millones.", message)
                return
            result, label = str(random.randint(low, high)), "🎯"
        await self._reply(room_id, f"{label} Resultado: {result}", message)

    async def _quote(self, room_id, uid, name, args, message):
        phrases = [
            "No todo progreso hace ruido; a veces consiste en seguir intentándolo.",
            "La constancia convierte los pasos pequeños en distancia recorrida.",
            "Escuchar antes de responder también es una forma de respeto.",
            "Una comunidad se construye con la participación de quienes la cuidan.",
        ]
        await self._reply(room_id, random.choice(phrases), message)

    async def _warn(self, room_id, moderator_uid, moderator_name, args, message):
        if not self._is_admin(moderator_uid):
            await self._reply(room_id, "Solo el equipo administrativo puede registrar advertencias.", message)
            return
        target_text, separator, reason = args.partition("|")
        target = self._mentioned_user(message)
        if not target or target[0] == moderator_uid:
            await self._reply(
                room_id,
                f"Uso: {self.settings.command_prefix}advertir | <motivo>. Responde al mensaje de la persona a la que corresponde la advertencia.",
                message,
            )
            return
        warning_id = self.store.add_warning(
            room_id, target[0], target[1], moderator_uid, moderator_name,
            sanitize_reason(reason if separator else ""),
        )
        await self._reply(
            room_id,
            f"Advertencia #{warning_id} registrada para {target[1]}. "
            "Es un registro interno: no elimina ni silencia mensajes en Anarchy.",
            message,
        )

    async def _warnings(self, room_id, requester_uid, name, args, message):
        if not self._is_admin(requester_uid):
            await self._reply(room_id, "Solo el equipo administrativo puede consultar advertencias.", message)
            return
        target = self._mentioned_user(message)
        if not target and self._has_recipient_target_intent(message):
            await self._reply(
                room_id,
                "No pude verificar esa cuenta. No mostraré el registro completo "
                "por una mención que Anarchy no identificó.",
                message,
            )
            return
        target_uid = target[0] if target else ""
        records = self.store.warnings(room_id, target_uid or None)
        if not records:
            await self._reply(room_id, "No hay advertencias registradas para esa consulta.", message)
            return
        lines = ["⚖️ REGISTRO DE MODERACIÓN"]
        for row in records[:10]:
            state = "activa" if row["active"] else "retirada"
            lines.append(f"#{row['id']} · {safe_display_name(row.get('target_name'))} · {state} · {row['reason']}")
        await self._reply(room_id, "\n".join(lines), message)

    async def _unwarn(self, room_id, moderator_uid, name, args, message):
        if not self._is_admin(moderator_uid):
            await self._reply(room_id, "Solo el equipo administrativo puede retirar advertencias.", message)
            return
        try:
            warning_id = int(args.strip())
        except ValueError:
            await self._reply(room_id, f"Uso: {self.settings.command_prefix}quitaradvertencia <ID>", message)
            return
        if self.store.remove_warning(room_id, warning_id, moderator_uid):
            await self._reply(room_id, f"La advertencia #{warning_id} fue retirada.", message)
        else:
            await self._reply(room_id, "No encontré una advertencia activa con ese ID en esta sala.", message)

    async def _topic_filters(self, room_id, uid, name, args, message):
        if not self._is_admin(uid):
            await self._reply(room_id, "Solo el equipo administrativo puede configurar los filtros estrictos.", message)
            return
        action = str(args or "").strip().casefold()
        if action in {"activar", "on", "encender"}:
            self.store.set_setting(room_id, "sensitive_topic_filters_enabled", "1")
            getattr(self, "_sensitive_topic_filter_settings_cache", {}).pop(str(room_id), None)
            response = (
                "Los filtros estrictos están activados en esta sala. "
                "Stella emitirá una advertencia inmediata ante cualquiera de los temas prohibidos."
            )
        elif action in {"desactivar", "off", "apagar"}:
            self.store.set_setting(room_id, "sensitive_topic_filters_enabled", "0")
            getattr(self, "_sensitive_topic_filter_settings_cache", {}).pop(str(room_id), None)
            cooldowns = getattr(self, "_sensitive_topic_warning_cooldown", {})
            for key in list(cooldowns):
                if isinstance(key, tuple) and key[0] == str(room_id):
                    cooldowns.pop(key, None)
            response = "Los filtros estrictos están desactivados en esta sala."
        elif action in {"estado", "config", "configuracion", ""}:
            enabled = self._sensitive_topic_filters_enabled(room_id)
            response = (
                "🛡️ FILTROS ESTRICTOS DE TEMAS PROHIBIDOS\n"
                f"Estado: {'activados' if enabled else 'desactivados'}\n"
                "Alcance: advertencia inmediata ante temas sexuales o explícitos, aborto, identidad/orientación de género, religión, autolesiones, violencia grave y discursos de odio.\n"
                "Las sanciones, si corresponden, las determina el staff.\n"
                f"Uso: {self.settings.command_prefix}filtros activar|desactivar|estado"
            )
        else:
            response = f"Uso: {self.settings.command_prefix}filtros activar|desactivar|estado"
        await self._reply(room_id, response, message)

    async def _antispam(self, room_id, uid, name, args, message):
        if not self._is_admin(uid):
            await self._reply(room_id, "Solo el equipo administrativo puede configurar el antispam.", message)
            return
        parts = args.casefold().replace("í", "i").split(maxsplit=1)
        action = parts[0] if parts else "estado"
        value = parts[1].strip() if len(parts) > 1 else ""
        settings = {
            "limite": ("antispam_max_messages", 3, 20),
            "mensajes": ("antispam_max_messages", 3, 20),
            "ventana": ("antispam_window_seconds", 3, 60),
            "repeticiones": ("antispam_repeat_limit", 2, 10),
            "enlaces": ("antispam_max_links", 2, 12),
            "menciones": ("antispam_max_mentions", 3, 20),
        }
        if action in {"activar", "on", "encender"}:
            self.store.set_setting(room_id, "antispam_enabled", "1")
            response = "El antispam está activado en esta sala."
        elif action in {"desactivar", "off", "apagar"}:
            self.store.set_setting(room_id, "antispam_enabled", "0")
            response = "El antispam está desactivado en esta sala."
        elif action in settings:
            key, low, high = settings[action]
            try:
                number = int(value)
            except ValueError:
                number = -1
            if not low <= number <= high:
                response = f"Valor inválido. Rango permitido: {low}-{high}."
            else:
                self.store.set_setting(room_id, key, str(number))
                response = f"Configuración antispam actualizada: {action} = {number}."
        elif action in {"estado", "config", "configuracion", ""}:
            cfg = self._antispam_config(room_id)
            response = (
                "🛡️ CONFIGURACIÓN ANTISPAM\n"
                f"Estado: {'activado' if cfg['enabled'] else 'desactivado'}\n"
                f"Límite: {cfg['max_messages']} mensajes / {cfg['window_seconds']} s\n"
                f"Repeticiones: {cfg['repeat_limit']}\n"
                f"Máximo de enlaces: {cfg['max_links']} · menciones: {cfg['max_mentions']}\n"
                f"Usos: {self.settings.command_prefix}antispam on|off; limite N; ventana N; "
                "repeticiones N; enlaces N; menciones N."
            )
        else:
            response = f"Uso: {self.settings.command_prefix}antispam estado|on|off|limite N|ventana N|repeticiones N|enlaces N|menciones N"
        await self._reply(room_id, response, message)

    async def _poll(self, room_id, uid, name, args, message):
        parts = args.split(maxsplit=1)
        action = parts[0].casefold() if parts else ""
        rest = parts[1] if len(parts) > 1 else ""
        if action not in {"crear", "create", "votar", "vote", "resultado", "resultados", "results", "cerrar", "close", "lista", "listar", "list"} and "|" in args:
            action, rest = "crear", args
        if action in {"crear", "create"}:
            values = split_arguments(rest)
            if len(values) < 3 or not values[0]:
                await self._reply(room_id, f"Uso: {self.settings.command_prefix}encuesta crear Pregunta | opción 1 | opción 2 [| ...]", message)
                return
            question, options = values[0], [v for v in values[1:9] if v]
            try:
                poll_id = self.store.create_poll(room_id, uid, question, options)
            except ValueError:
                await self._reply(room_id, "Una encuesta necesita entre 2 y 8 opciones.", message)
                return
            await self._reply(room_id, f"📊 Encuesta #{poll_id}: {question}\n" + "\n".join(f"{i+1}. {option}" for i, option in enumerate(options)) + f"\nVota con {self.settings.command_prefix}encuesta votar {poll_id} <número>.", message)
        elif action in {"votar", "vote"}:
            values = rest.split()
            try:
                poll_id, option = int(values[0]), int(values[1]) - 1
            except (ValueError, IndexError):
                await self._reply(room_id, f"Uso: {self.settings.command_prefix}encuesta votar <ID> <opción>", message)
                return
            result = self.store.vote_poll(room_id, poll_id, uid, option)
            labels = {"ok": "Tu voto quedó registrado. Puedes cambiarlo mientras la encuesta siga abierta.", "missing": "No encontré esa encuesta en esta sala.", "closed": "Esa encuesta ya está cerrada.", "invalid_option": "Esa opción no existe."}
            await self._reply(room_id, labels.get(result, "No pude registrar el voto."), message)
        elif action in {"resultado", "resultados", "results"}:
            try:
                poll_id = int(rest.strip())
            except ValueError:
                await self._reply(room_id, "Uso: !encuesta resultados <ID>", message)
                return
            poll = self.store.get_poll(room_id, poll_id)
            if not poll:
                await self._reply(room_id, "No encontré esa encuesta en esta sala.", message)
                return
            lines = [f"📊 {poll['question']} · {poll['total_votes']} votos"]
            for index, option in enumerate(poll["options"]):
                count = poll["results"].get(index, 0)
                lines.append(f"{index+1}. {option}: {count}")
            lines.append("Estado: cerrada" if poll["closed"] else "Estado: abierta")
            await self._reply(room_id, "\n".join(lines), message)
        elif action in {"cerrar", "close"}:
            try:
                poll_id = int(rest.strip())
            except ValueError:
                await self._reply(room_id, "Uso: !encuesta cerrar <ID>", message)
                return
            result = self.store.close_poll(room_id, poll_id, uid, self._is_admin(uid))
            labels = {"ok": "Encuesta cerrada.", "missing": "No encontré esa encuesta.", "closed": "La encuesta ya estaba cerrada.", "denied": "Solo quien creó la encuesta o un administrador puede cerrarla."}
            await self._reply(room_id, labels.get(result, "No pude cerrar la encuesta."), message)
        elif action in {"lista", "listar", "list"}:
            polls = self.store.list_polls(room_id)
            await self._reply(room_id, "\n".join([ "📊 ENCUESTAS" ] + [f"#{p['id']} · {p['question']} · {'cerrada' if p['closed'] else 'abierta'}" for p in polls]) if polls else "No hay encuestas en esta sala.", message)
        else:
            await self._reply(room_id, f"Uso: {self.settings.command_prefix}encuesta crear|votar|resultados|cerrar|lista ...", message)

    async def _event(self, room_id, uid, name, args, message):
        parts = args.split(maxsplit=1)
        action = parts[0].casefold() if parts else "lista"
        rest = parts[1] if len(parts) > 1 else ""
        if action in {"crear", "create"}:
            values = split_arguments(rest)
            if len(values) < 2:
                await self._reply(room_id, f"Uso: {self.settings.command_prefix}evento crear 2026-12-01T19:00:00-03:00 | Título | Lugar | Descripción", message)
                return
            try:
                starts = datetime.fromisoformat(values[0].replace("Z", "+00:00"))
                if starts.tzinfo is None:
                    raise ValueError("timezone required")
                title = values[1]
                location = values[2] if len(values) > 2 else ""
                description = values[3] if len(values) > 3 else ""
                event_timestamp = starts.timestamp()
                if event_timestamp <= time.time() or event_timestamp > time.time() + 180 * 86400:
                    raise ValueError("event date must be within the next 180 days")
                event_id = self.store.create_event(room_id, uid, title, event_timestamp, location, description)
            except ValueError:
                await self._reply(room_id, "La fecha debe ser ISO 8601 e incluir zona horaria, por ejemplo 2026-12-01T19:00:00-03:00.", message)
                return
            await self._reply(room_id, f"📅 Evento #{event_id} creado: {title}\nFecha: {starts.isoformat()}\nLugar: {location or 'Por definir'}\nApúntate con {self.settings.command_prefix}evento apuntarse {event_id}.", message)
        elif action in {"lista", "listar", "list"}:
            events = self.store.list_events(room_id)
            if not events:
                await self._reply(room_id, "No hay eventos próximos registrados en esta sala.", message)
                return
            lines = ["📅 PRÓXIMOS EVENTOS"]
            for event in events:
                date_label = datetime.fromtimestamp(float(event["starts_at"]), timezone.utc).astimezone().isoformat(timespec="minutes")
                lines.append(f"#{event['id']} · {event['title']} · {date_label} · {event['attendees']} asistentes · {event['location']}")
            await self._reply(room_id, "\n".join(lines), message)
        elif action in {"apuntarse", "asistir", "rsvp"}:
            try:
                event_id = int(rest.strip())
            except ValueError:
                await self._reply(room_id, "Uso: !evento apuntarse <ID>", message)
                return
            result = self.store.rsvp_event(room_id, event_id, uid, name)
            labels = {"ok": "Tu asistencia quedó registrada.", "missing": "No encontré ese evento en esta sala.", "closed": "Ese evento está cerrado."}
            await self._reply(room_id, labels.get(result, "No pude registrar tu asistencia."), message)
        elif action in {"cerrar", "close"}:
            try:
                event_id = int(rest.strip())
            except ValueError:
                await self._reply(room_id, "Uso: !evento cerrar <ID>", message)
                return
            result = self.store.close_event(room_id, event_id, uid, self._is_admin(uid))
            labels = {"ok": "Evento cerrado.", "missing": "No encontré ese evento.", "closed": "El evento ya estaba cerrado.", "denied": "Solo quien creó el evento o un administrador puede cerrarlo."}
            await self._reply(room_id, labels.get(result, "No pude cerrar el evento."), message)
        else:
            await self._reply(room_id, f"Uso: {self.settings.command_prefix}evento crear|lista|apuntarse|cerrar ...", message)

    async def _notifications(self, room_id, uid, name, args, message):
        """Personal inbox scoped to the current room; no private platform delivery."""
        parts = str(args or "").strip().split(maxsplit=1)
        action = parts[0].casefold() if parts else "lista"
        rest = parts[1].strip() if len(parts) > 1 else ""
        if action in {"leer", "lista", "listar", "list", "nuevas", "no_leidas", "no-leidas", "todas", "todo"}:
            unread = action not in {"todas", "todo"}
            rows = self.store.list_notifications(room_id, uid, unread_only=unread, limit=10)
            if not rows:
                await self._reply(room_id, "No tienes avisos pendientes en esta sala.", message)
                return
            lines = ["✦ TU BANDEJA DE NOTIFICACIONES ✦"]
            for item in rows:
                stamp = datetime.fromtimestamp(float(item["created_at"]), timezone.utc).astimezone().strftime("%d-%m %H:%M")
                title = safe_display_name(item.get("title"), fallback="Aviso", max_length=100)
                body = safe_display_name(item.get("body"), fallback="Sin contenido", max_length=300)
                lines.append(f"#{item['id']} · {title}\n{body} · {stamp}")
            lines.append(f"Marca los avisos como leídos con {self.settings.command_prefix}notificaciones marcar.")
            await self._reply(room_id, "\n".join(lines), message)
        elif action in {"marcar", "leidas", "leídos", "leidos", "read"}:
            ids = None
            if rest:
                try:
                    ids = [int(value) for value in rest.replace(",", " ").split()[:20]]
                except ValueError:
                    await self._reply(room_id, "Indica IDs numéricos o usa !notificaciones marcar para marcar todos.", message)
                    return
            count = self.store.mark_notifications_read(room_id, uid, ids)
            await self._reply(room_id, f"Marqué {count} aviso(s) como leído(s).", message)
        elif action in {"borrar", "limpiar", "vaciar", "clear"}:
            count = self.store.clear_notifications(room_id, uid)
            await self._reply(room_id, f"Eliminé {count} aviso(s) de tu bandeja en esta sala.", message)
        else:
            await self._reply(
                room_id,
                f"Uso: {self.settings.command_prefix}notificaciones [lista|marcar [IDs]|borrar].",
                message,
            )

    async def _activity(self, room_id, uid, name, args, message):
        period = args.casefold().strip()
        if period not in {"", "hoy", "semana"}:
            await self._reply(room_id, "Uso: !actividad hoy|semana.", message)
            return
        days = 1 if period == "hoy" else 7
        rows = self.store.activity_summary(room_id, days=days)
        if not rows:
            await self._reply(room_id, "No hay actividad agregada para ese periodo.", message)
            return
        total = sum(int(row.get("total_messages", 0)) for row in rows)
        label = "HOY" if days == 1 else "ÚLTIMOS SIETE DÍAS"
        await self._reply(
            room_id,
            f"📈 ACTIVIDAD · {label}\n"
            f"Mensajes registrados: {total}\n"
            f"Participantes activos: {len(rows)}",
            message,
        )

    async def _auto_reply(self, room_id, uid, name, args, message):
        if not self._is_admin(uid):
            await self._reply(room_id, "Solo el equipo administrativo puede configurar respuestas automáticas.", message)
            return
        command = str(message.get("_stella_command") or "").casefold()
        parts = args.split(maxsplit=1)
        action = parts[0].casefold() if parts else ""
        rest = parts[1] if len(parts) > 1 else ""
        enabled = self.store.get_setting(room_id, "auto_replies_enabled", "1") == "1"
        if command == "respuestas" and action in {"", "estado", "status"}:
            await self._reply(room_id, f"Respuestas automáticas: {'activadas' if enabled else 'desactivadas'}.", message)
        elif command == "respuestas" and action in {"on", "activar", "encender"}:
            self.store.set_setting(room_id, "auto_replies_enabled", "1")
            await self._reply(room_id, "Respuestas automáticas activadas.", message)
        elif command == "respuestas" and action in {"off", "desactivar", "apagar"}:
            self.store.set_setting(room_id, "auto_replies_enabled", "0")
            await self._reply(room_id, "Respuestas automáticas desactivadas.", message)
        elif action in {"añadir", "agregar", "add"}:
            values = split_arguments(rest, 2)
            if len(values) < 2 or not values[0] or not values[1]:
                await self._reply(room_id, "Uso: !respuesta añadir palabra o frase | respuesta", message)
                return
            rule_id = self.store.add_auto_reply(room_id, values[0], values[1])
            await self._reply(room_id, f"Respuesta automática #{rule_id} creada. Solo se aplica a llamadas dirigidas a Stella o respuestas a sus mensajes.", message)
        elif action in {"quitar", "eliminar", "remove"}:
            try:
                rule_id = int(rest.strip())
            except ValueError:
                await self._reply(room_id, "Uso: !respuesta eliminar <ID>", message)
                return
            await self._reply(room_id, "Respuesta eliminada." if self.store.remove_auto_reply(room_id, rule_id) else "No encontré esa respuesta.", message)
        elif action in {"lista", "listar", "list"}:
            rules = self.store.auto_reply_rules(room_id)
            lines = ["🤖 RESPUESTAS AUTOMÁTICAS"] + [f"#{r['id']} · {r['trigger_text']} → {r['response_text']}" for r in rules]
            await self._reply(room_id, "\n".join(lines) if rules else "No hay respuestas automáticas configuradas.", message)
        else:
            await self._reply(room_id, "Usos: !respuestas estado|on|off · !respuesta añadir|lista|eliminar ID.", message)

    async def _stella_presence(self, room_id, uid, name, args, message):
        """Backward-compatible notice: room-wide invitations are handled automatically."""
        await self._reply(
            room_id,
            "Mi participación ya funciona automáticamente: no necesitas activar !presencia. "
            "Solo intervengo cuando el mensaje invita claramente al chat a opinar o ayudar, "
            "y mantengo pausas para no saturar la sala. Para detener mis respuestas, usa el "
            "control de silencio global.",
            message,
        )

    async def _vector_memory_command(self, room_id, uid, name, args, message):
        action, _, query = args.partition(" ")
        action = action.casefold().strip()
        key = f"vector_memory_enabled:{uid}"
        ai_key = f"ai_memory_enabled:{uid}"
        vector_memory = getattr(self, "vector_memory", None)
        ai_memory = getattr(self, "ai_memory", None)
        if action in {"conversacion", "conversación", "contexto", "context"}:
            subaction = query.casefold().strip()
            if subaction in {"activar", "on", "encender"}:
                enabled = await ai_memory.set_enabled(room_id, uid, True) if ai_memory is not None else False
                if enabled:
                    self.store.set_setting(room_id, ai_key, "1")
                    self.store.set_setting(room_id, f"ai_memory_opt_out:{uid}", "0")
                    await self._restore_ai_memory(room_id, uid, f"{room_id}:{uid}")
                    await self._reply(room_id, "Memoria de conversación activada. Guardaré hasta 10 turnos tuyos y de Stella en esta sala, durante el plazo configurado. Puedes desactivarla o borrarla cuando quieras.", message)
                else:
                    await self._reply(room_id, "No pude activar la memoria persistente. Comprueba la conexión con Qdrant antes de intentarlo de nuevo.", message)
            elif subaction in {"desactivar", "off", "apagar"}:
                self.store.set_setting(room_id, ai_key, "0")
                self.store.set_setting(room_id, f"ai_memory_opt_out:{uid}", "1")
                self.ai_core.forget(f"{room_id}:{uid}")
                deleted = await ai_memory.set_enabled(room_id, uid, False) if ai_memory is not None else False
                await self._reply(room_id, "Memoria de conversación desactivada y contexto local eliminado." + ("" if deleted else " No pude confirmar el borrado remoto; revisa la conexión de Qdrant."), message)
            elif subaction in {"olvidar", "borrar", "forget"}:
                self.ai_core.forget(f"{room_id}:{uid}")
                enabled = await ai_memory.is_enabled(room_id, uid) if ai_memory is not None else False
                deleted = await ai_memory.clear(room_id, uid) if enabled and ai_memory is not None else False
                await self._reply(room_id, "Contexto de conversación eliminado." + (" También borré los turnos recientes; tus recuerdos duraderos se conservan y la memoria sigue activada." if deleted else " No pude confirmar el borrado persistente."), message)
            else:
                enabled = await self._ai_memory_enabled(room_id, uid)
                status = ai_memory.status if ai_memory is not None else "no inicializada"
                await self._reply(room_id, f"Memoria de conversación: {'activada' if enabled else 'desactivada'}; {status}. Usa !memoria conversacion activar|desactivar|olvidar.", message)
            return
        if action in {"guardar", "recordar", "anotar"}:
            if not query.strip():
                await self._reply(room_id, "Uso: !memoria guardar <dato>. La memoria de conversación debe estar activada.", message)
                return
            identifier = (
                await ai_memory.remember_fact(room_id, uid, query.strip(), topic="nota")
                if ai_memory is not None and await self._ai_memory_enabled(room_id, uid)
                else None
            )
            await self._reply(
                room_id,
                f"Guardé ese recuerdo con el ID {identifier}."
                if identifier else
                "No pude guardarlo. Activa !memoria conversacion activar y evita incluir credenciales o datos sensibles.",
                message,
            )
        elif action in {"recuerdos", "lista", "listar"}:
            facts = (
                await ai_memory.load_facts(room_id, uid)
                if ai_memory is not None and await self._ai_memory_enabled(room_id, uid)
                else []
            )
            if not facts:
                await self._reply(room_id, "Todavía no tienes recuerdos duraderos guardados en esta sala. Puedes usar !memoria guardar <dato>.", message)
            else:
                lines = ["✦ TUS RECUERDOS DURADEROS ✦"]
                lines.extend(
                    f"[{item['id']}] ({item['topic']}) {item['content']}"
                    for item in facts[-20:]
                )
                lines.append("Borra uno con !memoria borrar <ID>.")
                await self._reply(room_id, "\n".join(lines), message)
        elif action in {"borrar", "eliminar"}:
            if not query.strip():
                await self._reply(room_id, "Uso: !memoria borrar <ID>. Consulta tus IDs con !memoria recuerdos.", message)
                return
            deleted = (
                await ai_memory.forget_fact(room_id, uid, query.strip())
                if ai_memory is not None and await self._ai_memory_enabled(room_id, uid)
                else False
            )
            await self._reply(
                room_id,
                "Recuerdo eliminado."
                if deleted else "No encontré ese ID o no pude eliminarlo.",
                message,
            )
        elif action in {"off", "desactivar", "privado"}:
            self.store.set_setting(room_id, key, "0")
            self.store.set_setting(room_id, ai_key, "0")
            self.store.set_setting(room_id, f"ai_memory_opt_out:{uid}", "1")
            if vector_memory is not None:
                await vector_memory.forget_user(room_id, uid)
            self.ai_core.forget(f"{room_id}:{uid}")
            deleted = await ai_memory.set_enabled(room_id, uid, False) if ai_memory is not None else False
            await self._reply(room_id, "Desactivé la memoria semántica y la memoria de conversación; el contexto local también fue eliminado." + ("" if deleted else " No pude confirmar el borrado persistente de la conversación."), message)
        elif action in {"on", "activar"}:
            self.store.set_setting(room_id, key, "1")
            await self._reply(room_id, "Memoria semántica activada para tus próximos mensajes en esta sala. Para conservar el hilo de !ia tras reinicios, activa también !memoria conversacion activar.", message)
        elif action in {"olvidar", "borrar", "forget"}:
            self.store.set_setting(room_id, f"ai_memory_opt_out:{uid}", "1")
            if vector_memory is not None:
                await vector_memory.forget_user(room_id, uid)
            self.ai_core.forget(f"{room_id}:{uid}")
            deleted = await ai_memory.forget(room_id, uid) if ai_memory is not None else False
            await self._reply(room_id, "Eliminé tus recuerdos disponibles de esta sala." + ("" if deleted else " No pude confirmar el borrado de la memoria de conversación."), message)
        elif action in {"buscar", "search"} and query.strip():
            enabled = self.store.get_setting(room_id, key, "0") == "1"
            results = await vector_memory.search(room_id, query.strip(), uid, limit=5) if vector_memory is not None and enabled else []
            lines = ["TUS RECUERDOS DE ESTA SALA"] + [f"• {item.get('content', '')[:500]}" for item in results]
            await self._reply(room_id, "\n".join(lines) if results else "No encontré tus mensajes relevantes o la memoria no está activada.", message)
        else:
            memory_status = vector_memory.status if vector_memory is not None else "no inicializada en este proceso"
            retention_days = vector_memory.retention_days if vector_memory is not None else 30
            enabled = self.store.get_setting(room_id, key, "0") == "1"
            ai_enabled = await self._ai_memory_enabled(room_id, uid)
            ai_status = ai_memory.status if ai_memory is not None else "no inicializada"
            await self._reply(room_id, f"Memoria semántica: {memory_status}; tu estado: {'activada' if enabled else 'desactivada'}. Memoria de conversación: {'activada' if ai_enabled else 'desactivada'}; {ai_status}; retención semántica: {retention_days} días. Usa !memoria conversacion activar|desactivar|olvidar.", message)

    async def _ai(self, room_id, uid, name, args, message):
        action, _, query = args.partition(" ")
        action = action.casefold().strip()
        session_key = str(room_id) + ":" + str(uid)
        if action in {"estado", "status"}:
            await self._reply(room_id, self.ai_core.status() + "\n" + self.ai.status(), message)
            return
        if action in {"olvidar", "forget", "limpiar"}:
            removed = self.ai.forget_session(session_key)
            core_removed = self.ai_core.forget(session_key)
            ai_memory = getattr(self, "ai_memory", None)
            memory_enabled = await ai_memory.is_enabled(room_id, uid) if ai_memory is not None else False
            persistent_removed = await ai_memory.clear(room_id, uid) if memory_enabled and ai_memory is not None else False
            await self._reply(
                room_id,
                "He eliminado el contexto local y la memoria persistente disponible."
                if removed or core_removed or persistent_removed
                else "No había contexto de conversación guardado en esta sala.",
                message,
            )
            return
        if action in {"ayuda", "help"}:
            await self._reply(room_id, "🤖 ASISTENTE STELLA\n!ia <consulta> o !asistente <consulta>\n!ia preguntar <consulta> · !ia estado · !ia olvidar\n!ia probar|guardian|diagnostico [ADMIN].", message)
            return
        if action in {"probar", "guardian", "diagnostico", "diagnostics"} and not self._is_admin(uid):
            await self._reply(room_id, "Este control de IA requiere un UID autorizado en ADMIN_UIDS.", message)
            return
        if action == "probar":
            answer = await self.ai.ask("Responde únicamente OK.", system="Prueba de conectividad. Responde únicamente OK.")
            ok = bool(answer) and not answer.casefold().startswith(("no pude", "no hay proveedor"))
            await self._reply(room_id, ("Prueba de IA superada. " if ok else "La prueba de IA falló. ") + self.ai.status(), message)
            return
        task_map = {
            "guardian": ("guardian", query or "Realiza una revisión preventiva del estado de seguridad.", ""),
            "diagnostico": ("diagnostics", query or "Realiza un diagnóstico general de capacidades y límites.", ""),
            "diagnostics": ("diagnostics", query or "Realiza un diagnóstico general de capacidades y límites.", ""),
            "resumir": ("chat_summary", query, ""),
            "corregir": ("text_analysis", query, "Corrige ortografía y gramática sin cambiar el significado."),
            "reescribir": ("text_analysis", query, "Reescribe con claridad conservando todos los datos."),
            "extraer": ("text_analysis", query, "Extrae nombres, fechas, cifras y puntos explícitos."),
            "contradicciones": ("text_analysis", query, "Identifica contradicciones internas."),
        }
        if action in task_map:
            task, task_text, extra = task_map[action]
            if not task_text.strip():
                await self._reply(room_id, f"Uso: !ia {action} <texto>.", message)
                return
            answer = await self.ai_core.task_response(task, task_text, self.services.ai_request, extra_instructions=extra, rate_key=uid)
            await self._reply(room_id, answer, message)
            return
        prompt = query.strip() if action in {"preguntar", "ask"} else args.strip()
        if not prompt:
            await self._reply(room_id, f"Uso: {self.settings.command_prefix}ia <consulta>, !ia estado o !ia olvidar.", message)
            return
        await self._ai_assist(room_id, uid, name, prompt, message)

    async def _voice_command(self, room_id, uid, name, args, message):
        command = str(message.get("_stella_command") or "").casefold().strip()
        if command == "voz" and args.casefold().strip() in {"participantes", "hablando", "estado"}:
            mode = "hablando" if args.casefold().strip() == "hablando" else "participantes"
            await self._reply(room_id, format_voice_state(room_id, mode), message)
            return
        if command == "reproducir":
            if not args.strip():
                await self._reply(room_id, "Uso: !reproducir <archivo>. Consulta !dj archivos para ver los audios locales disponibles.", message)
                return
            ok, response = await self.voice.enqueue_local_track(room_id, args.strip(), enqueue=False)
            await self._reply(room_id, response, message)
            return
        dj_aliases = {
            "pausa": "pausa", "pausar": "pausa",
            "reanudar": "reanudar", "continuar": "reanudar",
            "saltar": "saltar", "cola": "cola",
            "djdetener": "detener", "djstop": "detener",
        }
        if command in dj_aliases:
            command, args = "dj", dj_aliases[command]
        elif command == "silenciolectura":
            command, args = "noleer", ""
        if command == "dj":
            action, _, rest = args.partition(" ")
            if action.casefold() in {"youtube", "yt"}:
                await self._reply(room_id, self.voice.youtube_search_message(rest), message)
                return
            if action.casefold() in {"buscar", "search"}:
                if not rest.strip():
                    await self._reply(room_id, "Indica qué quieres escuchar. Ejemplo: !dj buscar música ambiental.", message)
                    return
                await self.voice.search_music_interactive(
                    room_id, rest, reply_id=str(message.get("messageId") or message.get("id") or "") or None
                )
                return
            if action.casefold() in {"ambiente", "mood"}:
                if not rest.strip():
                    await self._reply(room_id, "Indica el ambiente que buscas. Ejemplo: !dj ambiente concentración.", message)
                    return
                from stella.astra import resolve_music_mood
                await self.voice.search_music_interactive(
                    room_id, resolve_music_mood(rest),
                    reply_id=str(message.get("messageId") or message.get("id") or "") or None,
                )
                return
            if action.casefold() in {"favorito", "favoritos", "favorite", "favorites", "probar", "test"} and not self._is_admin(uid):
                await self._reply(room_id, "Este control del DJ requiere permisos de administrador.", message)
                return
            if action.casefold() in {"favorito", "favoritos", "favorite", "favorites"}:
                playlist = self.store.list_playlists(room_id, uid)
                if not any(row["name"].casefold() == "favoritos" for row in playlist):
                    self.store.create_playlist(room_id, uid, "Favoritos")
                subcommand, _, operand = rest.partition(" ")
                subcommand = subcommand.casefold().strip()
                operand = operand.strip()
                # Keep the historic short form !dj favorito <resultado>.
                if not subcommand or subcommand in {"lista", "listar", "list"}:
                    tracks = self.store.playlist_tracks(room_id, uid, "Favoritos")
                    body = "\n".join(f"{i}. {track['title']} — {track['creator']}" for i, track in enumerate(tracks, 1)) or "Todavía no guardaste pistas."
                    await self._reply(room_id, "⭐ TUS FAVORITOS\n" + body, message)
                    return
                if subcommand.isdigit():
                    operand, subcommand = subcommand, "guardar"
                if subcommand in {"guardar", "agregar", "añadir", "save"}:
                    try:
                        number = int(operand)
                    except ValueError:
                        number = 0
                    saved = self.voice.search_results.get(room_id) or {}
                    items = saved.get("items") or []
                    if saved.get("expires", 0) <= time.monotonic() or not 1 <= number <= len(items):
                        await self._reply(room_id, "Primero busca pistas con !dj buscar y elige un número válido.", message)
                        return
                    result = self.store.add_playlist_track(room_id, uid, "Favoritos", items[number - 1])
                    await self._reply(room_id, "⭐ Pista guardada en Favoritos." if result == "ok" else "No pude guardar esa pista.", message)
                    return
                if subcommand in {"reproducir", "play"}:
                    try:
                        number = int(operand)
                    except ValueError:
                        number = 0
                    tracks = self.store.playlist_tracks(room_id, uid, "Favoritos")
                    if not 1 <= number <= len(tracks):
                        await self._reply(room_id, "No encontré ese favorito.", message)
                        return
                    ok, response = await self.voice.enqueue_saved_track(room_id, tracks[number - 1], enqueue=False)
                    await self._reply(room_id, response, message)
                    return
                if subcommand in {"quitar", "eliminar", "borrar", "remove", "delete"}:
                    try:
                        number = int(operand)
                    except ValueError:
                        number = 0
                    removed = self.store.remove_playlist_track(room_id, uid, "Favoritos", number)
                    await self._reply(room_id, "Favorito eliminado." if removed else "No encontré ese favorito.", message)
                    return
                await self._reply(room_id, "Usa !dj favorito lista|guardar <resultado>|reproducir <número>|quitar <número>.", message)
                return
        handled, response = await self.voice.handle_command(room_id, command, args)
        if handled:
            await self._reply(room_id, response, message)
            return
        await self._reply(
            room_id,
            "No reconocí esa acción de voz o DJ. Usa !dj ayuda para ver los controles de música, "
            "o !tts para consultar los ajustes de lectura.",
            message,
        )

    async def cleanup_memory(self) -> None:
        """Run bounded local and Qdrant retention cleanup without user interaction."""
        try:
            self.ai_core.cleanup()
        except Exception as exc:
            log.warning("Temporary AI context cleanup failed (%s).", type(exc).__name__)
        consciousness = getattr(self, "consciousness", None)
        if consciousness is not None:
            consciousness.cleanup()
        try:
            self.store.cleanup_expired()
        except Exception as exc:
            log.warning("Local data retention cleanup failed (%s).", type(exc).__name__)
        for label, component in (
            ("conversation", getattr(self, "ai_memory", None)),
            ("semantic", getattr(self, "vector_memory", None)),
        ):
            cleanup = getattr(component, "cleanup", None)
            if not callable(cleanup):
                continue
            try:
                await cleanup()
            except Exception as exc:
                log.warning("%s memory cleanup failed (%s).", label, type(exc).__name__)

    async def close(self) -> None:
        tasks = tuple(getattr(self, "_background_tasks", ()))
        if tasks:
            _, pending = await asyncio.wait(tasks, timeout=2.0)
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
        await self.voice.close()
        vector_memory = getattr(self, "vector_memory", None)
        if vector_memory is not None:
            await vector_memory.close()
        ai_memory = getattr(self, "ai_memory", None)
        if ai_memory is not None:
            await ai_memory.close()
        shared_state = getattr(self, "shared_state", None)
        if shared_state is not None:
            await shared_state.close()
        await self.ai.close()
        await self.services.close()
        if self.voice_platform is not self.platform:
            await self.voice_platform.close()
        await self.platform.close()
        archive = getattr(self, "room_archive", None)
        close_archive = getattr(archive, "close", None)
        if callable(close_archive):
            await close_archive()

    async def _research(self, room_id, uid, name, args, message):
        mode, separator, query = args.partition(" ")
        if mode.casefold() not in {"comparar", "verificar", "cronologia", "cronología", "informe"}:
            query = args
            mode = "general"
        query = query.strip()
        if not query:
            await self._reply(room_id, "Uso: !investigar [comparar|verificar|cronologia|informe] <tema>.", message)
            return
        results = await self.services.research(query)
        if not results:
            await self._reply(room_id, "No pude obtener resultados de investigación verificables. Inténtalo con otro enfoque.", message)
            return
        selected = results[:6]
        source_context = "\n\n".join(
            f"[{index}] {item['title']} ({item.get('domain', '')})\n"
            f"Extracto: {item.get('snippet', '')}\nURL: {item['url']}"
            for index, item in enumerate(selected, 1)
        )
        mode_instruction = {
            "general": "Resume los hallazgos principales.",
            "comparar": "Compara las fuentes y señala coincidencias y diferencias.",
            "verificar": "Separa afirmaciones respaldadas, contradichas y no verificables.",
            "cronologia": "Ordena los hechos solo cuando las fuentes aporten fechas explícitas.",
            "cronología": "Ordena los hechos solo cuando las fuentes aporten fechas explícitas.",
            "informe": "Redacta un informe con contexto, hallazgos, límites y conclusión.",
        }.get(mode.casefold(), "Resume los hallazgos principales.")
        summary = await self.ai_core.summarize_research(
            query,
            source_context,
            request_func=self.services.ai_request,
            rate_key=uid,
            mode=mode,
        )
        lines = [f"🔎 INVESTIGACIÓN · {query[:160]}", summary[:3600], "", "FUENTES CONSULTADAS"]
        for index, item in enumerate(selected, 1):
            lines.append(f"[{index}] {item['title']} · {item.get('domain', '')}")
            if item.get("attribution"):
                lines.append(item["attribution"])
            lines.append(item["url"])
        await self._reply(room_id, "\n".join(lines), message)

    async def _inspect(self, room_id, uid, name, args, message):
        urls = extract_message_urls(args)
        if not urls:
            await self._reply(room_id, "No encontré enlaces en el texto indicado. Uso: !analizar <texto o enlaces>", message)
            return
        lines = ["🔗 REVISIÓN PRELIMINAR DE ENLACES"]
        for url in urls[:8]:
            policy = classify_link_policy(url)
            if policy.get("blocked"):
                lines.append(f"⛔ {url}\n{policy.get('reason') or 'Destino restringido por la política de la comunidad.'}")
                continue
            signals = inspect_link_signals(url)
            lines.append(url + "\n" + format_link_signals(signals))
        lines.append("La revisión es heurística y no garantiza que un destino sea seguro. No se descargan ni ejecutan archivos.")
        await self._reply(room_id, "\n\n".join(lines), message)

    def _help(self, topic: str = "") -> str:
        p = self.settings.command_prefix
        sections = {
            "GENERAL E IA": [
                f"{p}ayuda [categoría] · {p}menu · {p}ping · {p}miuid · {p}perfil",
                f"{p}asistente <consulta> · {p}ia <consulta> · {p}ia estado · {p}ia olvidar",
                f"{p}memoria conversacion activar|desactivar|olvidar · {p}memoria buscar <consulta>",
                "Continuidad por hilos y temas; roleplay sin mezclar conversaciones ni controlar personajes ajenos.",
                f"{p}investigar <tema> · {p}analizar <enlace> · {p}analizartexto <modo> <texto>",
                f"{p}calcular <operación> · {p}traducir <idioma> | <texto> · {p}fecha · {p}zona <Area/Ciudad>",
            ],
            "SOCIAL Y COMUNIDAD": [
                f"{p}interaccion · {p}abrazo · {p}beso · {p}acariciar · {p}consolar · {p}felicitar · {p}saludar",
                f"{p}patada · {p}golpe · {p}cachetada · {p}morder · {p}empujar · {p}proteger · {p}ayudar · {p}apoyar",
                f"{p}bailar · {p}cosquillas · {p}chocar · {p}acompañar · {p}asustar · {p}curar · {p}cargar · {p}regañar",
                f"{p}admirar · {p}dormir · {p}ignorar · {p}mirar · {p}invitar · {p}regalar · {p}roast (respondiendo a un mensaje) · {p}ship A + B",
                f"{p}encuesta crear|votar|resultados|cerrar|lista · {p}evento crear|lista|apuntarse|cerrar",
            ],
            "JUEGOS": [
                f"{p}trivia · {p}responder <1-4> · {p}adivina · {p}intento <número>",
                f"{p}azar <mín> <máx> · {p}azar dado|moneda · {p}verdad · {p}8ball <pregunta> · {p}elige A | B",
                f"{p}chiste · {p}frase · {p}reto",
            ],
            "MODERACIÓN Y ADMINISTRACIÓN": [
                f"{p}advertir <UID> | <motivo> · {p}advertencias [UID] · {p}quitaradvertencia <ID>",
                f"{p}antispam activar|desactivar · {p}actividad · {p}respuesta añadir|quitar|lista · {p}estado",
            ],
            "MÚSICA Y VOZ": [
                f"{p}join · {p}salirsala · {p}voz · {p}leer · {p}noleer · {p}tts voces|voz|velocidad|volumen",
                f"{p}dj buscar · reproducir · encolar · cola · pausa · reanudar · saltar · detener · volumen",
            ],
        }
        aliases = {
            "ia": "GENERAL E IA", "inteligencia": "GENERAL E IA", "general": "GENERAL E IA",
            "social": "SOCIAL Y COMUNIDAD", "comunidad": "SOCIAL Y COMUNIDAD",
            "juegos": "JUEGOS", "entretenimiento": "JUEGOS",
            "admin": "MODERACIÓN Y ADMINISTRACIÓN", "administracion": "MODERACIÓN Y ADMINISTRACIÓN",
            "moderacion": "MODERACIÓN Y ADMINISTRACIÓN",
            "musica": "MÚSICA Y VOZ", "voz": "MÚSICA Y VOZ", "dj": "MÚSICA Y VOZ",
        }
        requested = str(topic or "").strip().casefold()
        selected = aliases.get(requested)
        if requested and requested not in {"todo", "todos", "completo", "all"} and not selected:
            return "Categorías disponibles: ia, social, juegos, comunidad, musica y admin.\nEjemplo: !ayuda social"
        lines = ["✦ STELLA · COMANDOS", f"Prefijo: {p}", f"Consulta una categoría con {p}ayuda <categoría>."]
        for title, entries in sections.items():
            if selected and title != selected:
                continue
            lines.append(f"\n{title}")
            lines.extend(entries)
        return "\n".join(lines)
