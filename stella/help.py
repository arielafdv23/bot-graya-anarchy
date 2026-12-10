"""General command catalogue for Stella."""
from __future__ import annotations
import unicodedata
from functools import lru_cache

SEPARATOR = "[C] ━━━━━━━━━━━ ✦ ━━━━━━━━━━━"

def _normalize(value: str) -> str:
    value = unicodedata.normalize("NFKD", str(value or "").casefold())
    return "".join(c for c in value if not unicodedata.combining(c)).strip()

def _sections(p: str):
    return [
        ("1. AYUDA E INTELIGENCIA ARTIFICIAL", [
            f"▸ {p}ayuda [categoría] · {p}menu — Guía por secciones.",
            f"▸ {p}asistente <consulta> · {p}ia <consulta> — Conversación e instrucciones.",
            f"▸ {p}ia ayuda|preguntar <consulta>|estado|olvidar.",
            f"▸ Memoria automática: guarda contexto útil sin comandos · {p}memoria recuerdos|borrar <ID>|desactivar.",
            f"▸ {p}investigar <tema> — general, comparar, verificar, cronologia o informe.",
            f"▸ {p}analizartexto <modo> <texto> · {p}analizar <texto o enlaces> · {p}ortografia <texto>.",
            f"▸ {p}calcular <operación> · {p}traducir <idioma> | <texto>.",
        ]),
        ("2. SOCIAL Y PERFILES", [
            f"▸ {p}perfil (respondiendo a un mensaje) · {p}bio <texto|-> · {p}miestado <texto|->.",
            f"▸ {p}tienda [comprar titulo] · {p}titulo <texto|-> — Título personalizado permanente (1.000.000 puntos).",
            f"▸ {p}actividad [hoy|semana] · {p}afinidad|amistad (respondiendo a un mensaje) · {p}interaccion (respondiendo a un mensaje).",
            f"▸ {p}notificaciones [lista|todas|marcar [IDs]|borrar] — Bandeja personal de avisos de esta sala.",
            f"▸ Afecto: {p}abrazo|abrazar · {p}beso|besar · {p}acariciar · {p}mimar · {p}acurrucar · {p}tomarmano · {p}arropar · {p}masajear · {p}lamer.",
            f"▸ Gestos: {p}sonreir · {p}guinar · {p}aplaudir · {p}agradecer · {p}disculparse · {p}admirar · {p}felicitar · {p}saludar.",
            f"▸ Apoyo: {p}consolar · {p}escuchar · {p}animar · {p}apoyar · {p}ayudar · {p}proteger · {p}rescatar · {p}curar.",
            f"▸ Juego: {p}patada · {p}golpe · {p}cachetada · {p}nalgada|nalguear · {p}morder · {p}empujar · {p}cosquillas · {p}asustar · {p}bromear · {p}despeinar.",
            f"▸ Sociales: {p}pasear · {p}bailar · {p}chocar · {p}invitar · {p}compartir · {p}recibir · {p}despedir · {p}acompañar.",
            f"▸ Creativas: {p}cantar · {p}cocinar · {p}dedicar · {p}sorprender · {p}brindar · {p}peinar · {p}cargar · {p}dormir · {p}ignorar · {p}mirar · {p}regañar · {p}regalar.",
            f"▸ Vínculos: {p}roast (responde al mensaje) · {p}regalo [mensaje] (responde al mensaje) · {p}muro.",
        ]),
        ("3. JUEGOS, ECONOMÍA Y COMUNIDAD", [
            f"▸ {p}trivia · {p}responder <1-4> · {p}adivina · {p}intento <número> · {p}duelo (responde al mensaje).",
            f"▸ {p}ship <persona1> + <persona2> · {p}azar <mín> <máx>|dado|moneda.",
            f"▸ {p}verdad · {p}8ball <pregunta> · {p}elige <opciones> · {p}chiste · {p}frase · {p}reto.",
            f"▸ {p}puntos · {p}ranking · {p}daily|diario (+5.000 cada 24 h) · {p}trabajar (+10.000 cada 30 s, tope de 50.000 por 24 h) · {p}pagar <cantidad|todo> (responde al mensaje).",
            f"▸ {p}movimientos [cantidad] — Consulta tus últimos movimientos económicos (máximo 20).",
            f"▸ {p}banco — Consulta tu saldo disponible, ahorro y patrimonio.",
            f"▸ {p}banco depositar <cantidad|todo> · {p}banco retirar <cantidad|todo> — Mueve puntos entre tu cartera y el banco.",
            f"▸ {p}banco historial [1-20] — Consulta tus últimos movimientos bancarios.",
            f"▸ {p}daily y {p}diario comparten una recompensa de 5.000 puntos cada 24 horas.",
            f"▸ {p}ruleta <cantidad|todo> <rojo|negro|par|impar|bajo|alto|0-36> — Ruleta europea.",
            f"▸ {p}apostar <puntos|todo> (responde al mensaje) · {p}aceptarapuesta <ID> · {p}rechazarapuesta <ID> · {p}misapuestas — Retos de dados entre miembros.",
            f"▸ {p}encuesta <pregunta> | <opción 1> | <opción 2> — votar, resultados, cerrar, lista.",
            f"▸ {p}evento|eventos — lista, crear, apuntarse o cerrar por ID.",
            "▸ Los comandos de economía están desactivados en la sala 191.",
        ]),
        ("4. MÚSICA, VOZ Y LECTURA", [
            f"▸ {p}join · {p}salirsala · {p}voz participantes|hablando|estado.",
            f"▸ {p}dj buscar <tema> · resultados 1|2 · reproducir|encolar <n> · cola · actual.",
            f"▸ {p}dj youtube <tema> · abre la búsqueda en YouTube; no se retransmite a LiveKit.",
            f"▸ {p}dj ayuda · pausa|reanudar|saltar|detener|volumen <0-100>|fuentes|ambiente <tema>.",
            "▸ Fuentes de audio para LiveKit: Internet Archive · Wikimedia Commons · Openverse · ccMixter · Audius · Jamendo (opcional).",
            f"▸ {p}dj quitar <n>|mover <a> <b>|vaciar|repetir off|una|cola.",
            f"▸ {p}dj transicion <0-2000>|duck on|off|estado — Fundido y atenuación durante TTS.",
            f"▸ {p}dj archivos|añadir <archivo> · {p}reproducir <archivo> — Audio local.",
            f"▸ {p}dj favorito lista|guardar <n>|reproducir <n>|quitar <n>.",
            f"▸ {p}playlist crear|lista|agregar|ver|reproducir|borrar.",
            f"▸ {p}volumen <0-100>|subirvolumen|bajarvolumen|silencio.",
            f"▸ {p}leer|noleer · {p}tts voces|probar|voz|velocidad|volumen|enlaces|menciones.",
            f"▸ {p}volumenlectura <0-100>|subirvolumenlectura|bajarvolumenlectura|silenciolectura.",
        ]),
        ("5. UTILIDADES Y MULTIMEDIA", [
            f"▸ {p}fecha · {p}zona <Area/Ciudad>.",
            f"▸ {p}multimedia imagen|video|audio <búsqueda> · {p}imagen <búsqueda> · {p}video <búsqueda> · {p}audio <búsqueda>.",
            f"▸ {p}ping · {p}miuid.",
        ]),
        ("6. MEMORIA, CONTEXTO Y PRIVACIDAD", [
            f"▸ {p}memoria recuerdos — Consulta tus recuerdos personales disponibles.",
            f"▸ {p}memoria borrar <ID> — Elimina un recuerdo guardado.",
            f"▸ {p}memoria desactivar|activar — Controla tu memoria personal en esta sala.",
            "▸ La memoria personal es independiente del archivo cronológico de actividad de la sala.",
            "▸ Stella recupera el hilo citado o el tema relacionado de la misma sala cuando le hablan.",
            "▸ Stella no inicia conversaciones por iniciativa propia; responde a menciones, respuestas dirigidas a ella o comandos.",
            "▸ El roleplay mantiene la escena y el personaje de Stella sin controlar personajes ajenos.",
        ]),
    ]

def build_admin_commands_help_text(prefix: str = "!") -> str:
    p = str(prefix or "!").strip() or "!"
    entries = [
        f"▸ {p}admin|centro [resumen|actividad|antispam|avisos|historial] — Centro de administración.",
        f"▸ {p}estado|sistema|diagnostico — Estado operativo de Stella.",
        f"▸ {p}fuentes|saludfuentes — Estado de proveedores y servicios externos.",
        f"▸ {p}metricas|rendimiento — Métricas del proceso.",
        f"▸ {p}autotest|laboratorio — Ejecuta las pruebas internas.",
        f"▸ {p}advertir <UID> | <motivo> · {p}advertencias [UID] · {p}quitaradvertencia <ID>.",
        f"▸ {p}antispam [estado|activar|desactivar|limite <n>|ventana <seg>|repeticiones <n>|enlaces <n>|menciones <n>].",
        f"▸ {p}filtros [estado|activar|desactivar] — Advertencia ante temas prohibidos serios; ignora bromas claras.",
        f"▸ {p}respuestas — Gestiona respuestas automáticas de la sala.",
        f"▸ {p}perfilbot <texto> · {p}avatarbot <acción> — Perfil del bot.",
        f"▸ {p}eliminarmensajes — Elimina mensajes propios de Stella cuando la API lo permite.",
        f"▸ {p}mencionar — Responde al mensaje de una persona para destacar su nombre.",
        f"▸ {p}silenciarchat · {p}hablarchat — Control global de conversación (solo propietario).",
        f"▸ {p}regalarpuntos <cantidad> (responde al mensaje) — Entrega puntos a un miembro (solo propietario).",
        f"▸ {p}darmepuntos <cantidad> — Añade puntos a tu propia cuenta (solo propietario).",
        f"▸ {p}quitarpuntos <cantidad>|todo (responde al mensaje) — Retira puntos a un miembro.",
        f"▸ {p}quitarpuntos todos CONFIRMAR — Reinicia los puntos disponibles de todas las cuentas.",
        f"▸ {p}quitarbanco <cantidad|todo> (responde al mensaje) — Retira puntos del banco de un miembro (solo propietario).",
        f"▸ {p}economia — Estadísticas globales del sistema económico (solo propietario).",
        f"▸ {p}auditarconomia — Revisa saldos y límites inconsistentes sin modificarlos (solo propietario).",
        f"▸ {p}miuid — Consulta tu UID para verificar la autorización.",
        "▸ Los resultados administrativos se muestran en la sala donde se ejecuta el comando. Los intentos no autorizados no reciben respuesta.",
    ]
    return "\n".join([
        "[CB] ✦ STELLA · ADMINISTRACIÓN ✦",
        "[C] Solo visible para UIDs autorizados.",
        SEPARATOR,
        "[C]",
        *[f"[C] {entry}" for entry in entries],
    ])


def _intro(p: str):
    accepted_prefixes = " · ".join(dict.fromkeys((p, "!", "-", "/")))
    return ["[CB] ✦ STELLA · GUÍA DE COMANDOS ✦",
            f"[C] Prefijos aceptados: {accepted_prefixes}",
            f"[C] Usa {p}menu para consultar el catálogo completo.",
            "[C] Puedes enviar comandos directamente con el prefijo; no necesitas mencionar a Stella.",
            "[C] Funciones generales · Comandos y accesos.", "[C]"]

@lru_cache(maxsize=16)
def build_commands_help_text(prefix: str = "!") -> str:
    p = str(prefix or "!").strip() or "!"
    lines = _intro(p)
    for title, entries in _sections(p):
        lines.extend([SEPARATOR, "[C]", f"[CB] ✦ {title} ✦", "[C]", *[f"[C] {e}" for e in entries]])
    return "\n".join(lines)

@lru_cache(maxsize=32)
def _build_blocks(prefix: str, max_units: int):
    p = str(prefix or "!").strip() or "!"
    blocks = []
    for i, (title, entries) in enumerate(_sections(p)):
        lines = [SEPARATOR, "[C]", f"[CB] ✦ {title} ✦", "[C]", *[f"[C] {e}" for e in entries]]
        if i == 0:
            lines = [*_intro(p), *lines]
        block = "\n".join(lines)
        if len(block.encode("utf-16-le")) // 2 > max_units:
            raise ValueError(f"La categoría {title} supera el límite del mensaje.")
        blocks.append(block)
    return tuple(blocks)

def build_commands_help_blocks(prefix: str = "!", max_units: int = 1800) -> list[str]:
    return list(_build_blocks(prefix, max_units))

ALIASES = {
    "ia":0,"general":0,"inteligencia":0,"investigacion":0,
    "social":1,"perfiles":1,"actividad":1,"interacciones":1,
    "juegos":2,"economia":2,"comunidad":2,"entretenimiento":2,
    "musica":3,"voz":3,"dj":3,"tts":3,
    "multimedia":4,"utilidades":4,
    "memoria":5,"contexto":5,"privacidad":5,
}

@lru_cache(maxsize=64)
def filter_commands_help_text(
    help_text: str,
    topic: str | None = None,
    *,
    include_admin: bool = True,
) -> str:
    """Filter the six public help categories; the admin catalogue is not a chat feature."""
    key = _normalize(topic or "")
    if not key or key in {"todo", "todos", "completo", "all", "menu"}:
        return str(help_text)
    index = ALIASES.get(key)
    if index is None:
        return "[CB] ✦ STELLA · GUÍA DE COMANDOS ✦\n[C] Categorías: ia, social, juegos, musica, multimedia, memoria."
    p = "!"
    for line in str(help_text).splitlines():
        if line.startswith("[C] Prefijos aceptados: "):
            accepted = line.split(": ", 1)[1]
            p = accepted.split(" · ", 1)[0].split(" / ", 1)[0].strip() or "!"
            break
    title, entries = _sections(p)[index]
    return "\n".join([f"[CB] ✦ STELLA · {title} ✦", SEPARATOR, "[C]", *[f"[C] {e}" for e in entries]])


# Economía: los comandos de apuesta y transferencia aceptan "todo" como cantidad.
