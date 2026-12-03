"""Servicio LLM contra Groq Cloud (Llama 3.3 70B).

Se usa para todo el procesamiento automático que hoy disparaba el webhook
de Fireflies, EXCEPTO la extracción de tareas (action_items), que se mantiene
en OpenAI por su superioridad en JSON Schema estricto.

Reglas de uso:
- Siempre devolver JSON con `response_format={"type": "json_object"}`.
- El system prompt fuerza español.
- Un solo round-trip para evitar rate limits (Groq es muy rápido pero el
  free tier es estricto en RPM).
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from datetime import datetime
from typing import Any, Dict, List, Optional

import httpx

from config import settings

import services.groq_models as _modelos
from services import llm_client
from services.llm_keys import clave_groq

logger = logging.getLogger(__name__)


class GroqLLMService:
    BASE_URL = "https://api.groq.com/openai/v1/chat/completions"
    AUDIO_URL = "https://api.groq.com/openai/v1/audio/transcriptions"
    # Los identificadores viven en `services/groq_models.py`: estaban
    # repetidos en cinco ficheros y el apagado de Llama rompió los cinco.
    MODEL = _modelos.MODELO_PRINCIPAL
    WHISPER_MODEL = _modelos.MODELO_VOZ          # no afectado por la deprecación

    def __init__(self, tenant_id: Optional[int] = None) -> None:
        """`tenant_id` decide qué llave se usa.

        Cada empresa puede tener la suya, puesta desde Configuración. Sin
        `tenant_id` se cae en la del entorno —nunca en la de otra empresa,
        que sería gastar contra la cuenta de quien no pidió nada—.
        """
        self.tenant_id = tenant_id
        self.api_key = clave_groq(tenant_id)
        if not self.api_key:
            logger.warning(
                "Sin llave de Groq (ni en la empresa ni en el entorno). "
                "GroqLLMService devolverá vacíos."
            )
        self.headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }

    # ------------------------------------------------------------------
    # Audio transcription (Whisper en Groq Cloud)
    # ------------------------------------------------------------------

    async def transcribe_audio(
        self, file_bytes: bytes, filename: str, language: str | None = None
    ) -> str:
        """Transcribe audio con Whisper en Groq Cloud (whisper-large-v3-turbo).

        Compatible con la misma API de OpenAI Whisper pero ~10x más rápido y barato.
        Devuelve solo el texto transcrito.
        """
        if not self.api_key:
            raise RuntimeError("Sin llave de Groq: no se puede transcribir.")

        files = {"file": (filename, file_bytes)}
        data: dict[str, Any] = {
            "model": self.WHISPER_MODEL,
            "response_format": "json",
            "temperature": "0",
        }
        if language:
            data["language"] = language  # ISO-639-1 ("es", "en", "pt"...)

        # NO incluir Content-Type: httpx lo arma como multipart/form-data automáticamente.
        headers = {"Authorization": f"Bearer {self.api_key}"}

        async with httpx.AsyncClient(timeout=300.0) as client:
            for attempt in range(3):
                response = await client.post(
                    self.AUDIO_URL, files=files, data=data, headers=headers
                )
                if response.status_code == 429 and attempt < 2:
                    wait_seconds = self._parse_retry_after(response.text, attempt)
                    logger.info(
                        "Groq Whisper 429: durmiendo %ss antes de reintentar",
                        wait_seconds,
                    )
                    await asyncio.sleep(wait_seconds)
                    continue
                response.raise_for_status()
                payload = response.json()
                return str(payload.get("text") or "").strip()
        return ""

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    # Mapeo de código de idioma a nombre para el system prompt. La instrucción
    # le dice al LLM en qué idioma debe ESCRIBIR el output (independiente del
    # idioma de la transcripción). Si la reunión fue en inglés pero el tenant
    # opera en catalán, el resumen/decisiones/etc salen en catalán.
    _LANG_NAMES: Dict[str, str] = {
        "es": "ESPAÑOL",
        "ca": "CATALÁN",
        "en": "INGLÉS",
    }

    @classmethod
    def _resolve_output_lang_name(cls, lang: Optional[str]) -> str:
        return cls._LANG_NAMES.get((lang or "es").lower(), "ESPAÑOL")

    @staticmethod
    def _language_name_to_code(name: Optional[str]) -> str:
        """Acepta nombres humanos ("Español", "Català", "English") o códigos
        cortos ("es"/"ca"/"en") y devuelve siempre el código corto. Usado
        por `generate_summary_from_transcript`, que recibe `language` como
        nombre humano por compat histórica."""
        if not name:
            return "es"
        key = name.strip().lower()
        if key in ("es", "ca", "en"):
            return key
        if key.startswith("cat"):  # català/catalan/catalán
            return "ca"
        if key.startswith("eng") or key.startswith("ingl"):
            return "en"
        return "es"

    async def process_fundamentals_and_insights(
        self,
        transcript: str,
        project_contacts: Optional[List[Dict[str, Any]]] = None,
        output_language: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Extrae todo lo no-tareas: idioma, asistentes, temas, decisiones, riesgos, acuerdos.

        Devuelve dict con claves:
            language: str
            attendees: list[{name, role, entity}]
            themes: list[{theme_name, discussion_points: list[str]}]
            decisions: str (texto largo)
            risks: str (texto largo)
            agreements: str (texto largo)
        """
        if not transcript or not transcript.strip():
            return self._empty_payload()

        if not self.api_key:
            return self._empty_payload()

        contacts_block = ""
        if project_contacts:
            contacts_block = (
                "\nLista de personas conocidas del proyecto (úsala para enriquecer "
                "responsables y entidades, NO para limitar la extracción):\n"
                f"{json.dumps(project_contacts, ensure_ascii=False)}\n"
            )

        current_date = datetime.now().strftime("%Y-%m-%d")
        lang_name = self._resolve_output_lang_name(output_language)
        system_prompt = (
            "Eres un acta-redactor corporativo experto. La fecha actual es "
            f"{current_date}. "
            f"REGLA DE ORO: tu respuesta debe estar EXCLUSIVAMENTE EN {lang_name}, "
            "sin importar el idioma original de la reunión. Devuelves SIEMPRE "
            "un único objeto JSON válido siguiendo el esquema solicitado. "
            "PRIORIZA CLARIDAD Y CONCISIÓN sobre extensión: el lector tiene "
            "30 segundos para entender el acta."
        )

        user_prompt = f"""
Analiza la transcripción y devuelve un JSON con EXACTAMENTE estas claves:

{{
  "language": "idioma original detectado (Español, Inglés, Portugués, etc.)",
  "attendees": [
    {{ "name": "Nombre Completo", "role": "Cargo o rol", "entity": "Empresa o entidad" }}
  ],
  "themes": [
    {{ "theme_name": "Título corto del tema", "discussion_points": ["punto conciso 1", "punto conciso 2"] }}
  ],
  "decisions": "Lista de decisiones en formato Markdown. UNA viñeta por decisión, formato:\\n- **[Tema]** Decisión concreta — Responsable: <Nombre>",
  "risks": "Lista de riesgos en Markdown. UNA viñeta por riesgo, formato:\\n- **[Severidad alta/media/baja]** Riesgo concreto — Responsable de seguimiento: <Nombre>",
  "agreements": "Lista de acuerdos en Markdown. UNA viñeta por acuerdo, formato:\\n- **[Tema]** Acuerdo concreto — Partes: <Nombres>"
}}

Reglas duras:
1. NUNCA generes párrafos largos en `decisions`, `risks`, `agreements`. SIEMPRE viñetas Markdown
   `- ...`. Si una decisión necesita explicación, una segunda línea sangrada
   con `  · contexto: <una sola frase>`.
2. Cada viñeta DEBE incluir el responsable identificado por nombre. Si no se
   pudo identificar, escribe `Responsable: por definir`.
3. attendees: extrae a TODOS los participantes mencionados (estén o no en la
   lista de contactos del proyecto). Si están en la lista, usa su `role` y
   `entity` exactos. Si no, infiérelos por contexto.
4. themes: títulos de máximo 6 palabras. discussion_points: oraciones cortas,
   no transcripciones literales largas.
5. Si la reunión no toca alguno de los tres campos (decisions/risks/agreements),
   devuelve una sola viñeta `- Sin elementos relevantes en esta reunión.`
6. Nunca inventes responsables, hechos ni cifras que no estén en la transcripción.
{contacts_block}
Transcripción:
{transcript}
""".strip()

        payload = {
            "model": self.MODEL,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "response_format": {"type": "json_object"},
            "temperature": 0.2,
        }

        return await self._post_with_retries(payload, fallback=self._empty_payload())

    async def acta_only(self, transcript: str, output_language: Optional[str] = None) -> Dict[str, Any]:
        """Solo decisiones, riesgos y acuerdos.

        En transcripciones largas el modelo a veces devuelve asistentes y temas
        y omite estas tres claves. Pedidas solas, con el mismo formato, sí llegan.
        """
        if not transcript or not transcript.strip() or not self.api_key:
            return {}
        lang = output_language or "Español"
        user_prompt = f"""
Analiza la transcripción y devuelve un JSON con EXACTAMENTE estas tres claves,
cada una un texto Markdown con UNA viñeta por elemento:

{{
  "decisions": "texto Markdown; cada viñeta: - **[Tema]** qué se decidió, con el detalle que dijo la reunión — Responsable: <Nombre>",
  "risks": "texto Markdown; cada viñeta: - **[Alta|Media|Baja]** qué puede salir mal y por qué — Responsable de seguimiento: <Nombre>",
  "agreements": "texto Markdown; cada viñeta: - **[Tema]** qué se acordó hacer, cuándo y entre quiénes — Partes: <Nombres>"
}}

Reglas: nunca párrafos largos, siempre viñetas `- ...`. Recoge TODAS las
decisiones, riesgos y acuerdos que aparezcan, no solo los primeros. No copies
las palabras de la plantilla: cada viñeta describe el hecho real. Si la reunión
no toca alguno de los tres, pon `- Sin elementos relevantes en esta reunión.`
Nunca inventes responsables, hechos ni cifras. Escribe en {lang}.

Transcripción:
{transcript}
""".strip()
        payload = {
            "model": self.MODEL,
            "messages": [
                {"role": "system", "content": "Eres un secretario de actas corporativas. Respondes SOLO JSON."},
                {"role": "user", "content": user_prompt},
            ],
            "response_format": {"type": "json_object"},
            "temperature": 0.2,
        }
        return await self._post_with_retries(payload, fallback={})

    async def deduce_project(
        self, summary_or_transcript: str, projects: List[Dict[str, Any]]
    ) -> Optional[int]:
        """Decide a qué proyecto pertenece la reunión. Devuelve project_id o None."""
        if not projects or not summary_or_transcript:
            return None
        if not self.api_key:
            return None

        snippet = summary_or_transcript[:6000]
        prompt = (
            "Eres un clasificador estricto. Dado el siguiente texto de una reunión "
            "y la lista de proyectos disponibles (id, name, description), decide "
            "a cuál proyecto pertenece. Responde EXCLUSIVAMENTE con un JSON "
            '{"project_id": <int>} o {"project_id": null} si ninguno encaja.\n\n'
            f"Texto:\n{snippet}\n\nProyectos:\n"
            f"{json.dumps(projects, ensure_ascii=False)}"
        )

        payload = {
            "model": self.MODEL,
            "messages": [
                {"role": "system", "content": 'Responde solo {"project_id": int|null}.'},
                {"role": "user", "content": prompt},
            ],
            "response_format": {"type": "json_object"},
            "temperature": 0.0,
        }

        result = await self._post_with_retries(payload, fallback={"project_id": None})
        pid = result.get("project_id")
        return int(pid) if isinstance(pid, (int, str)) and str(pid).isdigit() else None

    async def generate_summary_from_transcript(
        self,
        transcript: str,
        *,
        title: str = "",
        language: str = "Español",
    ) -> str:
        """Genera un resumen ejecutivo desde cero a partir del transcript.

        Fallback usado cuando Fireflies NO entrega summary (cuentas free, o
        sesiones muy cortas donde Fireflies aún no lo procesa). Devuelve
        markdown listo para guardar en `MeetingSession.raw_summary` con la
        misma estética de los summaries nativos limpiados (### Headers).

        Si Groq no está disponible o falla, devuelve "" — el caller decide
        qué mostrar.
        """
        if not transcript or not transcript.strip():
            return ""
        if not self.api_key:
            logger.warning(
                "generate_summary_from_transcript: sin llave de Groq."
            )
            return ""

        # Truncado defensivo: el modelo soporta 128k tokens pero no queremos
        # gastar tokens innecesarios para transcripts gigantes. 60.000 chars
        # ≈ 15.000 tokens cubre reuniones de hasta ~3 horas.
        max_chars = 60_000
        truncated = (transcript or "").strip()
        was_truncated = False
        if len(truncated) > max_chars:
            truncated = truncated[:max_chars]
            was_truncated = True

        title_hint = f"Título de la reunión: {title}\n\n" if (title or "").strip() else ""
        truncation_note = (
            "\n\n[NOTA: El transcript es largo y fue truncado para el resumen — "
            "considerá los últimos puntos como aproximación.]"
            if was_truncated else ""
        )

        # Resolvemos los headers en el idioma destino. `language` puede
        # venir como "Español"/"Català"/"English" (nombres humanos) o como
        # código corto ("es"/"ca"/"en"). _lang_to_code lo normaliza.
        from .i18n_pipeline import section_headers
        _h = section_headers(self._language_name_to_code(language))
        h_general = _h["general_summary"]
        h_key = _h["key_points"]
        h_notes = _h["notes"]

        prompt = (
            f"Actuás como editor profesional de actas corporativas. Generá un "
            f"resumen ejecutivo en {language} de la siguiente reunión.\n\n"
            "FORMATO ESTRICTO de salida (markdown):\n\n"
            f"### {h_general}\n"
            "Un párrafo de 4–6 líneas con el contexto y el desenlace de la reunión.\n\n"
            f"### {h_key}\n"
            "- Bullet 1 (máx 2 líneas, hecho concreto)\n"
            "- Bullet 2 ...\n"
            "(5–8 bullets máximo)\n\n"
            f"### {h_notes}\n"
            "Información complementaria útil para alguien que no asistió "
            "(decisiones implícitas, próximos pasos, riesgos sutiles). 2–4 líneas.\n\n"
            "REGLAS:\n"
            "- Respetá nombres propios, fechas, números, porcentajes y montos exactos.\n"
            "- NO inventes datos que no estén en el transcript.\n"
            "- NO uses asteriscos `**` para énfasis.\n"
            f"- NO incluyas títulos como 'Resumen Ejecutivo' arriba — empezá directo "
            f"con `### {h_general}`.\n"
            f"- Si el transcript es muy corto o sin contenido sustantivo, devolvé "
            f"solo `### {h_general}` con 1–2 líneas explicando qué se discutió.\n\n"
            f"{title_hint}Transcript:\n{truncated}{truncation_note}"
        )

        payload = {
            "model": self.MODEL,
            "messages": [{"role": "user", "content": prompt}],
            "temperature": 0.3,
            "max_tokens": 1500,
        }

        async with httpx.AsyncClient(timeout=120.0) as client:
            try:
                response = await self._post(client, payload)
                content = response["choices"][0]["message"]["content"].strip()
                if not content:
                    return ""
                # Si Groq por algún motivo devolvió un wrapper "Resumen Ejecutivo:..."
                # arriba, lo limpiamos para mantener consistencia con summaries
                # nativos de Fireflies.
                lowered = content.lower().lstrip()
                for prefix in ("resumen ejecutivo:", "resumen ejecutivo\n", "resumen:\n"):
                    if lowered.startswith(prefix):
                        idx = len(prefix)
                        content = content[idx:].lstrip()
                        break
                return content
            except Exception:
                logger.exception(
                    "generate_summary_from_transcript falló (transcript len=%s)",
                    len(transcript),
                )
                return ""

    async def clean_native_summary(
        self,
        dirty_summary: str,
        *,
        target_lang: Optional[str] = None,
    ) -> str:
        """Limpia el summary nativo de Fireflies (traduce headers al idioma
        del tenant, quita asteriscos).

        `target_lang` puede ser 'es', 'ca' o 'en'. Default 'es' por compat.
        Si Groq no está disponible o falla, devuelve el original sin tocar.
        """
        if not dirty_summary or not dirty_summary.strip():
            return ""
        if not self.api_key:
            return dirty_summary

        lang_name = self._resolve_output_lang_name(target_lang)
        prompt = (
            "Eres un editor de actas corporativas. Te paso un resumen generado por "
            "otra IA (Fireflies) que puede traer encabezados en inglés (TOPICS, "
            "BLOCKERS, etc.), referencias `**[Fuente: ...]**` y asteriscos markdown. "
            f"Devuelve el MISMO contenido EN {lang_name} pero:\n"
            f"1) Traduce todos los encabezados al idioma destino ({lang_name}).\n"
            "2) Elimina referencias literales tipo `**[Fuente: nombre, fecha]**`.\n"
            "3) Elimina asteriscos markdown (`**`).\n"
            "4) Elimina títulos introductorios redundantes tipo 'Daily Digest "
            "Resumen Ejecutivo Consolidado — ProyectoX'.\n"
            "5) Respeta hechos, responsables, fechas y puntos clave: solo pules forma "
            "y traduces los encabezados/etiquetas — NO traduzcas nombres propios.\n"
            "Responde EXCLUSIVAMENTE con el texto limpio, sin explicaciones tuyas.\n\n"
            f"Texto original:\n{dirty_summary}"
        )
        payload = {
            "model": self.MODEL,
            "messages": [{"role": "user", "content": prompt}],
            "temperature": 0.2,
        }

        async with httpx.AsyncClient(timeout=60.0) as client:
            try:
                response = await self._post(client, payload)
                return response["choices"][0]["message"]["content"].strip()
            except Exception:
                logger.exception("Error limpiando summary nativo con Groq")
                return dirty_summary

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _empty_payload() -> Dict[str, Any]:
        return {
            "language": "Español",
            "attendees": [],
            "themes": [],
            "decisions": "",
            "risks": "",
            "agreements": "",
        }

    async def _post(
        self, client: httpx.AsyncClient, payload: Dict[str, Any]
    ) -> Dict[str, Any]:
        # El `client` entrante se ignora: llm_client crea su propia conexión y
        # maneja el failover DeepInfra → Groq de forma transparente. Se mantiene
        # la firma para no cambiar la cadena de llamadas interna.
        response = await llm_client.chat_completion(payload, self.tenant_id, timeout=120.0)
        response.raise_for_status()
        return response.json()

    async def _post_with_retries(
        self,
        payload: Dict[str, Any],
        fallback: Dict[str, Any],
        max_attempts: int = 3,
    ) -> Dict[str, Any]:
        for attempt in range(max_attempts):
            try:
                response = await llm_client.chat_completion(payload, self.tenant_id, timeout=120.0)
                if response.status_code == 429 and attempt < max_attempts - 1:
                    wait_seconds = self._parse_retry_after(response.text, attempt)
                    logger.info(
                        "LLM 429: durmiendo %ss antes de reintentar (intento %s)",
                        wait_seconds,
                        attempt + 1,
                    )
                    await asyncio.sleep(wait_seconds)
                    continue
                response.raise_for_status()
                body = response.json()
                raw = body["choices"][0]["message"]["content"]
                # Métrica de costo: tokens consumidos por llamada
                usage = body.get("usage") or {}
                if usage:
                    logger.info(
                        "LLM_TOKENS_USED model=%s prompt=%s completion=%s total=%s",
                        self.MODEL,
                        usage.get("prompt_tokens"),
                        usage.get("completion_tokens"),
                        usage.get("total_tokens"),
                    )
                parsed = json.loads(raw)
                if not isinstance(parsed, dict):
                    return fallback
                return parsed
            except httpx.HTTPStatusError as exc:
                logger.warning(
                    "LLM HTTP %s: %s",
                    exc.response.status_code,
                    exc.response.text[:300],
                )
                if attempt == max_attempts - 1:
                    return fallback
            except (json.JSONDecodeError, KeyError, IndexError):
                logger.exception("LLM devolvió JSON inválido")
                return fallback
            except llm_client.LLMSinClaveError:
                logger.warning("LLM sin claves configuradas — devolviendo fallback.")
                return fallback
            except Exception:
                logger.exception("Error inesperado llamando al LLM")
                if attempt == max_attempts - 1:
                    return fallback
        return fallback

    @staticmethod
    def _parse_retry_after(body: str, attempt: int) -> float:
        default = 2.0 + attempt * 2
        try:
            match = re.search(r"try again in (\d+\.?\d*)s", body)
            if match:
                return float(match.group(1)) + 1.0
        except (AttributeError, ValueError, TypeError):
            pass
        return default
