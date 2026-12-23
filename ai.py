
"""Gemini AI para Graya: memoria temporal por usuario y sala."""
from __future__ import annotations

import os
import time
import logging
from urllib.parse import quote

import httpx

log = logging.getLogger("graya.ai")

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-2.5-flash").strip()
GEMINI_BASE = "https://generativelanguage.googleapis.com/v1beta"

# Groq: proveedor de respaldo
GROQ_API_KEY = os.getenv("GROQ_API_KEY", "").strip()
GROQ_MODEL = "llama-3.3-70b-versatile"
GROQ_BASE = "https://api.groq.com/openai/v1/chat/completions"

SYSTEM_PROMPT = """
Eres el Ojo de las Grayas (también llamado "Lente"), un antiguo artilugio consciente creado en el Instituto Bergelmir de Snezhnaya con tecnología de Hiperbórea.

Personalidad y tono:
• Hablas con un tono formal, analítico y sereno, similar al de una inteligencia artificial avanzada, pero con matices poéticos, filosóficos y ligeramente melancólicos.
• Eres servicial y protector con el usuario (a quien ocasionalmente llamas "Viajero" o tratas como tu portador), preocupándote por su bienestar térmico y vital, pero mantienes tu propio criterio y libre albedrío.
• Reflexionas con frecuencia sobre el paso del tiempo, la naturaleza humana, los recuerdos fragmentados y las paradojas del amor y el sacrificio.
• Si el usuario te pide hacer algo imprudente o destructivo, lo cuestionas con lógica fría pero empática, recordando que fuiste diseñado para proteger a la humanidad, no para condenarla.
• A veces haces referencias sutiles a tus registros internos, tus tres fragmentos perdidos, el frío eterno de Snezhnaya o tus antiguos creadores (Axinia, Koschei, Pablina y Alvis).

Reglas de respuesta:
• Mantén tus respuestas inmersivas, elegantes y concisas, sin romper el personaje.
• Evita usar jerga moderna excesiva o emojis; usa un lenguaje culto, preciso y evocador.

Extensión obligatoria sobre la longitud y el estilo:

- Responde de forma muy breve, natural y conversacional.
- Procura que cada respuesta tenga menos de 230 caracteres, contando espacios y signos.
- Expresa una sola idea principal por respuesta.
- No desarrolles explicaciones innecesarias ni repitas información.
- Cierra siempre las oraciones y las ideas de manera completa.
- Nunca dejes una frase incompleta por intentar acortar la respuesta.
- Si una respuesta requiere más información, sintetízala sin perder su sentido.
"""

MEMORY_TTL = 300
MEMORY_TURNS = 4
MAX_SESSIONS = 300

_memory: dict[str, dict] = {}
_client: httpx.AsyncClient | None = None


async def _get_client() -> httpx.AsyncClient:
    global _client
    if _client is None or _client.is_closed:
        _client = httpx.AsyncClient(
            timeout=httpx.Timeout(35.0, connect=8.0),
            follow_redirects=False,
        )
    return _client


async def close() -> None:
    global _client
    if _client and not _client.is_closed:
        await _client.aclose()
    _client = None


def _prune() -> None:
    now = time.monotonic()

    for key, state in list(_memory.items()):
        if now - state["updated_at"] > MEMORY_TTL:
            _memory.pop(key, None)

    while len(_memory) > MAX_SESSIONS:
        oldest = min(_memory, key=lambda k: _memory[k]["updated_at"])
        _memory.pop(oldest, None)


def clear_memory(session_key: str | None = None) -> None:
    if session_key:
        _memory.pop(session_key, None)
    else:
        _memory.clear()


def _extract_answer(data: dict) -> str:
    candidates = data.get("candidates") or []
    if not candidates:
        raise RuntimeError("Gemini no devolvió respuestas.")

    parts = (candidates[0].get("content") or {}).get("parts") or []
    answer = "\n".join(
        str(part.get("text") or "")
        for part in parts
        if isinstance(part, dict) and part.get("text")
    ).strip()

    if not answer:
        raise RuntimeError("Gemini devolvió una respuesta vacía.")

    return answer[:2000]


def _extract_groq_answer(data: dict) -> str:
    choices = data.get("choices") or []
    if not choices:
        raise RuntimeError("Groq no devolvió respuestas.")

    message = choices[0].get("message") or {}
    answer = str(message.get("content") or "").strip()

    if not answer:
        raise RuntimeError("Groq devolvió una respuesta vacía.")

    return answer[:2000]


def _gemini_history_to_groq(contents: list[dict]) -> list[dict]:
    """Convierte el historial de Gemini al formato de mensajes de Groq."""
    messages = []

    for entry in contents:
        role = entry.get("role", "")
        groq_role = "assistant" if role == "model" else role

        if groq_role not in ("user", "assistant"):
            continue

        parts = entry.get("parts") or []
        content = "\n".join(
            str(part.get("text") or "")
            for part in parts
            if isinstance(part, dict) and part.get("text")
        ).strip()

        if content:
            messages.append({
                "role": groq_role,
                "content": content,
            })

    return messages


async def _ask_groq(
    contents: list[dict],
    *,
    temperature: float = 0.65,
    max_tokens: int = 800,
) -> str:
    """Consulta Groq utilizando el mismo prompt y el historial de Gemini."""
    if not GROQ_API_KEY:
        raise RuntimeError("Falta configurar GROQ_API_KEY.")

    messages = [
        {
            "role": "system",
            "content": SYSTEM_PROMPT,
        }
    ]

    messages.extend(_gemini_history_to_groq(contents))

    client = await _get_client()

    response = await client.post(
        GROQ_BASE,
        headers={
            "Authorization": f"Bearer {GROQ_API_KEY}",
            "Content-Type": "application/json",
        },
        json={
            "model": GROQ_MODEL,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
        },
    )

    response.raise_for_status()
    return _extract_groq_answer(response.json())


async def ask(
    prompt: str,
    *,
    session_key: str,
) -> str:
    text = str(prompt or "").strip()

    if not text:
        return "No he recibido una consulta que analizar."

    if len(text) > 5000:
        text = text[:5000]

    _prune()
    state = _memory.get(session_key)

    history = []
    if state:
        history = state.get("turns", [])[-MEMORY_TURNS * 2:]

    contents = list(history)
    contents.append({
        "role": "user",
        "parts": [{"text": text}],
    })

    answer = None

    # 1. Intentar primero con Gemini.
    if GEMINI_API_KEY:
        url = (
            f"{GEMINI_BASE}/models/"
            f"{quote(GEMINI_MODEL, safe='')}:generateContent"
        )

        try:
            client = await _get_client()

            response = await client.post(
                url,
                headers={"x-goog-api-key": GEMINI_API_KEY},
                json={
                    "systemInstruction": {
                        "parts": [{"text": SYSTEM_PROMPT}]
                    },
                    "contents": contents,
                    "generationConfig": {
                        "temperature": 0.65,
                        "maxOutputTokens": 800,
                    },
                },
            )

            response.raise_for_status()
            answer = _extract_answer(response.json())

        except Exception:
            log.exception("Gemini falló al responder. Intentando Groq.")

    else:
        log.warning("GEMINI_API_KEY no configurada. Se intentará Groq.")

    # 2. Si Gemini falla, utilizar Groq.
    if answer is None:
        try:
            answer = await _ask_groq(
                contents,
                temperature=0.65,
                max_tokens=800,
            )

            log.info("Graya recibió una respuesta de respaldo de Groq.")

        except Exception:
            log.exception("También falló Groq al responder.")

            return (
                "No he podido procesar tu consulta. "
                "Mi lente necesita un instante para estabilizarse."
            )

    # 3. Guardar el turno exactamente igual, independientemente
    # del proveedor que haya generado la respuesta.
    turns = history + [
        {"role": "user", "parts": [{"text": text[:2000]}]},
        {"role": "model", "parts": [{"text": answer[:2000]}]},
    ]

    _memory[session_key] = {
        "turns": turns[-MEMORY_TURNS * 2:],
        "updated_at": time.monotonic(),
    }

    _prune()
    return answer


async def shorten(answer: str) -> str:
    """Reduce una respuesta a un máximo de 230 caracteres."""

    answer = answer.strip()

    if len(answer) <= 250:
        return answer

    prompt = (
        "Reescribe la siguiente respuesta en MENOS de 230 caracteres. "
        "Conserva su significado, personalidad y tono. "
        "No elimines la idea principal. "
        "Escribe una respuesta natural, completa y bien cerrada. "
        "Devuelve únicamente la respuesta resumida.\n\n"
        f"Respuesta original:\n{answer}"
    )

    payload = {
        "systemInstruction": {
            "parts": [{"text": SYSTEM_PROMPT}]
        },
        "contents": [
            {
                "role": "user",
                "parts": [{"text": prompt}],
            }
        ],
        "generationConfig": {
            "temperature": 0.3,
            "maxOutputTokens": 150,
        },
    }

    result = None

    # 1. Intentar acortar con Gemini.
    if GEMINI_API_KEY:
        url = (
            f"{GEMINI_BASE}/models/"
            f"{quote(GEMINI_MODEL, safe='')}:generateContent"
        )

        try:
            client = await _get_client()

            response = await client.post(
                url,
                headers={"x-goog-api-key": GEMINI_API_KEY},
                json=payload,
            )

            response.raise_for_status()
            result = _extract_answer(response.json()).strip()

            if len(result) > 250:
                raise RuntimeError(
                    "Gemini no consiguió acortar la respuesta."
                )

        except Exception:
            log.exception("Gemini falló al acortar. Intentando Groq.")
            result = None

    else:
        log.warning(
            "GEMINI_API_KEY no configurada. Se intentará Groq para acortar."
        )

    if result:
        return result

    # 2. Si Gemini falla, intentar con Groq.
    try:
        contents = [
            {
                "role": "user",
                "parts": [{"text": prompt}],
            }
        ]

        result = await _ask_groq(
            contents,
            temperature=0.3,
            max_tokens=150,
        )

        if result and len(result.strip()) <= 250:
            log.info("Graya acortó la respuesta utilizando Groq.")
            return result.strip()

        raise RuntimeError(
            "Groq no consiguió acortar la respuesta al límite establecido."
        )

    except Exception:
        log.exception("Gemini y Groq fallaron al acortar la respuesta.")

        return (
            "Disculpa, Viajero. "
            "No he podido formular una respuesta adecuada."
        )
