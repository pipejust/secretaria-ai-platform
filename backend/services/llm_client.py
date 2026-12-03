"""Cliente LLM — DeepInfra principal + Groq respaldo.

Migración 2026-12-03. Antes todas las llamadas a `chat/completions` iban
directo a `api.groq.com`. Ahora pasan por este módulo:

  - **DeepInfra atiende como principal** (cobra ~4× menos por el mismo
    modelo `openai/gpt-oss-120b`).
  - **Groq queda de respaldo**: entra si DeepInfra falla (timeout, error
    de red, HTTP 5xx) o si la empresa no tiene clave de DeepInfra.
  - **Sin clave de ningún proveedor** en la empresa: se lanza
    `RuntimeError` y el llamador debe traducirlo a 503 como ya hace hoy.

Cuerpo y modelo son los mismos para los dos proveedores (APIs compatibles
con OpenAI). La única diferencia que aplicamos: a `gpt-oss-*` le
mandamos `reasoning_effort: "low"` como parámetro del request — medido en
BuscoFácil: ~40 % menos tokens, misma calidad. Groq acepta el mismo
parámetro y no estorba.

Whisper (audio) NO pasa por aquí: sigue en `llm_groq.py` contra Groq. El
documento de migración (DEEPINFRA-PRIMERO-GROQ-RESPALDO.md §3.1) y la
oferta real de modelos de DeepInfra no incluyen `whisper-large-v3-turbo`,
que es lo que Acten usa para transcripción.

Las claves se leen por empresa a través de `services.llm_keys`; si una
sale vacía por configuración, el `_principal`/`_respaldo` la saltan. La
clave de un proveedor NUNCA se manda al otro.
"""

from __future__ import annotations

import logging
from typing import Optional
from urllib.parse import urlsplit

import httpx

from services import llm_keys

logger = logging.getLogger(__name__)

GROQ_BASE_URL = "https://api.groq.com/openai/v1"
DEEPINFRA_BASE_URL = "https://api.deepinfra.com/v1/openai"

# Modelos que pagan razonamiento como tokens de salida; conviene fijar
# nivel "low" para no inflar el costo.
MODELOS_CON_RAZONAMIENTO = {
    "openai/gpt-oss-20b",
    "openai/gpt-oss-120b",
}


class LLMSinClaveError(RuntimeError):
    """La empresa no tiene configurado ningún proveedor de chat LLM."""


def _principal(tenant_id: Optional[int]) -> tuple[str, str] | None:
    """(base_url, api_key) del proveedor principal. DeepInfra si hay clave;
    si no, Groq. None si ninguna está disponible."""
    k = llm_keys.clave_deepinfra(tenant_id)
    if k:
        return (DEEPINFRA_BASE_URL, k)
    k = llm_keys.clave_groq(tenant_id)
    if k:
        return (GROQ_BASE_URL, k)
    return None


def _respaldo(tenant_id: Optional[int], principal_base: str) -> tuple[str, str] | None:
    """(base_url, api_key) del respaldo. Solo cuando el principal es DeepInfra
    tiene sentido caer a Groq; si ya veníamos sirviendo con Groq, no hay otro
    adonde ir."""
    if principal_base != DEEPINFRA_BASE_URL:
        return None
    k = llm_keys.clave_groq(tenant_id)
    if k:
        return (GROQ_BASE_URL, k)
    return None


def _pedir_razonamiento_bajo(cuerpo: dict) -> None:
    modelo = cuerpo.get("model", "")
    if modelo in MODELOS_CON_RAZONAMIENTO:
        cuerpo.setdefault("reasoning_effort", "low")


def _host(base_url: str) -> str:
    return urlsplit(base_url).hostname or base_url


async def chat_completion(
    cuerpo: dict,
    tenant_id: Optional[int],
    *,
    timeout: float = 90.0,
) -> httpx.Response:
    """POST /chat/completions con failover a Groq si DeepInfra falla.

    Devuelve el `httpx.Response` tal cual para que el llamador siga usando
    `r.status_code`, `r.json()`, `r.text` como antes (los callsites de
    Groq ya hacían eso). Si el principal lanza excepción o devuelve 5xx y
    hay respaldo configurado, la respuesta viene del respaldo.

    Lanza `LLMSinClaveError` si la empresa no tiene ningún proveedor
    configurado. Los llamadores deben traducirlo a HTTP 503 con el mismo
    mensaje que ya devolvían cuando `clave_groq()` salía vacía.
    """
    conf_principal = _principal(tenant_id)
    if conf_principal is None:
        raise LLMSinClaveError(
            "Esta empresa no tiene clave de IA configurada. "
            "El administrador puede añadir DeepInfra o Groq en /admin/ajustes/ia."
        )
    base_principal, key_principal = conf_principal
    _pedir_razonamiento_bajo(cuerpo)
    headers = {"Authorization": f"Bearer {key_principal}", "Content-Type": "application/json"}
    url = f"{base_principal}/chat/completions"

    try:
        async with httpx.AsyncClient(timeout=timeout) as c:
            r = await c.post(url, json=cuerpo, headers=headers)
    except httpx.HTTPError as exc:
        logger.warning(
            "LLM principal %s falló (%s); intentando respaldo",
            _host(base_principal), exc.__class__.__name__,
        )
        return await _intentar_respaldo(cuerpo, tenant_id, base_principal, timeout, previo_exc=exc)

    # Un 5xx del proveedor también es motivo de failover (overload, bug suyo).
    # 4xx NO: si DeepInfra dice 401/422, Groq diría lo mismo (clave inválida,
    # cuerpo mal formado), caer a Groq solo gastaría la cuota de respaldo.
    if r.status_code >= 500 and _respaldo(tenant_id, base_principal) is not None:
        logger.warning(
            "LLM principal %s devolvió HTTP %s; intentando respaldo",
            _host(base_principal), r.status_code,
        )
        return await _intentar_respaldo(
            cuerpo, tenant_id, base_principal, timeout, previo_resp=r,
        )
    return r


async def _intentar_respaldo(
    cuerpo: dict,
    tenant_id: Optional[int],
    base_principal: str,
    timeout: float,
    previo_exc: Optional[Exception] = None,
    previo_resp: Optional[httpx.Response] = None,
) -> httpx.Response:
    conf = _respaldo(tenant_id, base_principal)
    if conf is None:
        if previo_exc is not None:
            raise previo_exc
        assert previo_resp is not None
        return previo_resp
    base, key = conf
    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
    async with httpx.AsyncClient(timeout=timeout) as c:
        return await c.post(f"{base}/chat/completions", json=cuerpo, headers=headers)


# ponytail: no implemento la comprobación «respaldo del texto» del documento
# §3.6. Allí aplica a anuncios inmobiliarios (precio, barrio); en Acten los
# campos de las reuniones (resumen, decisiones, tareas) son textos libres o
# estructuras derivadas, no datos que se puedan verificar carácter a carácter
# contra la transcripción. El failover por error de red / HTTP 5xx cubre el
# caso que importa: DeepInfra caído.
