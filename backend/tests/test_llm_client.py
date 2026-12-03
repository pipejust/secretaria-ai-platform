"""Tests del wrapper `services.llm_client`.

Cubre:
- DeepInfra atiende cuando hay clave.
- Groq atiende cuando no hay clave de DeepInfra.
- Fallback a Groq cuando DeepInfra lanza excepción de red.
- Fallback a Groq cuando DeepInfra devuelve HTTP 5xx.
- NO hay fallback cuando DeepInfra devuelve 4xx (sería gastar cuota inútilmente).
- Sin ninguna clave → LLMSinClaveError.
- `reasoning_effort: low` se añade solo para modelos gpt-oss.
- No hay fallback circular si ya veníamos sirviendo con Groq y falla.
"""

from __future__ import annotations

import httpx
import pytest

from services import llm_client, llm_keys


class _FakeResp:
    def __init__(self, status_code: int, body: dict | None = None, text: str = ""):
        self.status_code = status_code
        self._body = body or {}
        self.text = text or ""

    def json(self):
        return self._body

    def raise_for_status(self):
        if self.status_code >= 400:
            raise httpx.HTTPStatusError("error", request=None, response=None)  # type: ignore[arg-type]


class _FakeAsyncClient:
    """Reemplazo de httpx.AsyncClient que registra posts y devuelve la respuesta programada."""

    calls: list[tuple[str, dict]] = []
    responder = None  # callable(url) -> _FakeResp

    def __init__(self, *_, **__):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return False

    async def post(self, url, json=None, headers=None):  # noqa: A002
        _FakeAsyncClient.calls.append((url, json))
        resp = _FakeAsyncClient.responder(url) if _FakeAsyncClient.responder else _FakeResp(200, {"ok": True})
        if isinstance(resp, Exception):
            raise resp
        return resp


@pytest.fixture(autouse=True)
def _reset_fake(monkeypatch):
    _FakeAsyncClient.calls = []
    _FakeAsyncClient.responder = None
    monkeypatch.setattr(llm_client.httpx, "AsyncClient", _FakeAsyncClient)
    # Evita el cache de llm_keys entre tests.
    llm_keys._cache.clear()
    yield
    llm_keys._cache.clear()


def _mock_claves(monkeypatch, deepinfra: str = "", groq: str = ""):
    monkeypatch.setattr(llm_keys, "clave_deepinfra", lambda tenant_id=None: deepinfra)
    monkeypatch.setattr(llm_keys, "clave_groq", lambda tenant_id=None: groq)


@pytest.mark.asyncio
async def test_deepinfra_atiende_cuando_hay_clave(monkeypatch):
    _mock_claves(monkeypatch, deepinfra="DI", groq="GQ")
    _FakeAsyncClient.responder = lambda url: _FakeResp(200, {"choices": [{"message": {"content": "{}"}}]})
    await llm_client.chat_completion({"model": "openai/gpt-oss-120b"}, tenant_id=1)
    assert _FakeAsyncClient.calls[0][0].startswith(llm_client.DEEPINFRA_BASE_URL)
    assert len(_FakeAsyncClient.calls) == 1


@pytest.mark.asyncio
async def test_groq_atiende_cuando_no_hay_deepinfra(monkeypatch):
    _mock_claves(monkeypatch, deepinfra="", groq="GQ")
    _FakeAsyncClient.responder = lambda url: _FakeResp(200, {"choices": [{"message": {"content": "{}"}}]})
    await llm_client.chat_completion({"model": "openai/gpt-oss-120b"}, tenant_id=1)
    assert _FakeAsyncClient.calls[0][0].startswith(llm_client.GROQ_BASE_URL)
    assert len(_FakeAsyncClient.calls) == 1


@pytest.mark.asyncio
async def test_fallback_a_groq_si_deepinfra_red_cae(monkeypatch):
    _mock_claves(monkeypatch, deepinfra="DI", groq="GQ")

    def resp(url):
        if url.startswith(llm_client.DEEPINFRA_BASE_URL):
            return httpx.ConnectError("boom")
        return _FakeResp(200, {"choices": [{"message": {"content": "{}"}}]})
    _FakeAsyncClient.responder = resp
    r = await llm_client.chat_completion({"model": "openai/gpt-oss-120b"}, tenant_id=1)
    # Dos posts: DeepInfra falla → Groq ok.
    assert len(_FakeAsyncClient.calls) == 2
    assert _FakeAsyncClient.calls[0][0].startswith(llm_client.DEEPINFRA_BASE_URL)
    assert _FakeAsyncClient.calls[1][0].startswith(llm_client.GROQ_BASE_URL)
    assert r.status_code == 200


@pytest.mark.asyncio
async def test_fallback_a_groq_si_deepinfra_devuelve_5xx(monkeypatch):
    _mock_claves(monkeypatch, deepinfra="DI", groq="GQ")

    def resp(url):
        if url.startswith(llm_client.DEEPINFRA_BASE_URL):
            return _FakeResp(502, {}, text="bad gateway")
        return _FakeResp(200, {"choices": [{"message": {"content": "{}"}}]})
    _FakeAsyncClient.responder = resp
    r = await llm_client.chat_completion({"model": "openai/gpt-oss-120b"}, tenant_id=1)
    assert len(_FakeAsyncClient.calls) == 2
    assert r.status_code == 200


@pytest.mark.asyncio
async def test_no_fallback_si_deepinfra_devuelve_4xx(monkeypatch):
    """Un 4xx (clave inválida, cuerpo malformado) es problema del request:
    caer a Groq solo gastaría la cuota del respaldo con el mismo error."""
    _mock_claves(monkeypatch, deepinfra="DI", groq="GQ")
    _FakeAsyncClient.responder = lambda url: _FakeResp(401, {"error": "unauthorized"}, text="no")
    r = await llm_client.chat_completion({"model": "openai/gpt-oss-120b"}, tenant_id=1)
    assert len(_FakeAsyncClient.calls) == 1   # NO reintenta
    assert r.status_code == 401


@pytest.mark.asyncio
async def test_sin_claves_lanza_llm_sin_clave(monkeypatch):
    _mock_claves(monkeypatch, deepinfra="", groq="")
    with pytest.raises(llm_client.LLMSinClaveError):
        await llm_client.chat_completion({"model": "openai/gpt-oss-120b"}, tenant_id=1)


@pytest.mark.asyncio
async def test_reasoning_effort_se_agrega_para_gpt_oss(monkeypatch):
    _mock_claves(monkeypatch, deepinfra="DI", groq="GQ")
    _FakeAsyncClient.responder = lambda url: _FakeResp(200, {"choices": [{"message": {"content": "{}"}}]})
    cuerpo = {"model": "openai/gpt-oss-120b"}
    await llm_client.chat_completion(cuerpo, tenant_id=1)
    enviado = _FakeAsyncClient.calls[0][1]
    assert enviado["reasoning_effort"] == "low"


@pytest.mark.asyncio
async def test_reasoning_effort_no_se_agrega_para_otros_modelos(monkeypatch):
    _mock_claves(monkeypatch, deepinfra="DI", groq="GQ")
    _FakeAsyncClient.responder = lambda url: _FakeResp(200, {"choices": [{"message": {"content": "{}"}}]})
    cuerpo = {"model": "gpt-4o"}
    await llm_client.chat_completion(cuerpo, tenant_id=1)
    enviado = _FakeAsyncClient.calls[0][1]
    assert "reasoning_effort" not in enviado


@pytest.mark.asyncio
async def test_reasoning_effort_no_pisa_valor_existente(monkeypatch):
    _mock_claves(monkeypatch, deepinfra="DI", groq="GQ")
    _FakeAsyncClient.responder = lambda url: _FakeResp(200, {"choices": [{"message": {"content": "{}"}}]})
    cuerpo = {"model": "openai/gpt-oss-120b", "reasoning_effort": "high"}
    await llm_client.chat_completion(cuerpo, tenant_id=1)
    enviado = _FakeAsyncClient.calls[0][1]
    assert enviado["reasoning_effort"] == "high"


@pytest.mark.asyncio
async def test_sin_respaldo_si_groq_era_el_principal(monkeypatch):
    """Si el principal ya es Groq (porque no hay DeepInfra configurado), no
    hay a dónde más caer. La respuesta del Groq —incluso con 5xx— se devuelve
    tal cual sin segundo intento."""
    _mock_claves(monkeypatch, deepinfra="", groq="GQ")
    _FakeAsyncClient.responder = lambda url: _FakeResp(503, {}, text="overloaded")
    r = await llm_client.chat_completion({"model": "openai/gpt-oss-120b"}, tenant_id=1)
    assert len(_FakeAsyncClient.calls) == 1
    assert r.status_code == 503
