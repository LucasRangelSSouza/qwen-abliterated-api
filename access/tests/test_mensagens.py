"""Spec 110: /v1/messages (formato Anthropic) repassado cru ao 9Router da conta Claude, com stream e cota pelo uso real."""
import json

import httpx
import pytest_asyncio

from tests.conftest import Rig, sse_response


def ev(tipo: str, **o) -> bytes:
    return f"event: {tipo}\ndata: {json.dumps({'type': tipo, **o})}\n\n".encode()


STREAM = [
    ev("message_start", message={"id": "m1", "model": "claude-sonnet-5-5", "usage": {"input_tokens": 100, "cache_creation_input_tokens": 50, "cache_read_input_tokens": 20000, "output_tokens": 1}}),
    ev("content_block_start", index=0, content_block={"type": "text", "text": ""}),
    ev("content_block_delta", index=0, delta={"type": "text_delta", "text": "oi"}),
    ev("message_delta", delta={"stop_reason": "end_turn"}, usage={"output_tokens": 30}),
    ev("message_stop"),
]
CORPO = {"model": "agente", "max_tokens": 32000, "stream": True, "messages": [{"role": "user", "content": "oi"}]}


@pytest_asyncio.fixture
async def rig_cc(tmp_path):
    r = Rig(tmp_path, claude_router_url="http://cc/rt-cerebro-ia", claude_router_key="sk-router")
    await r.start()
    r.up.cc = []
    r.up.cc_status = 200

    async def handler(request: httpx.Request, body):
        if request.url.path.startswith("/rt-cerebro-ia/v1/messages"):
            r.up.cc.append((request.url.path, body, dict(request.headers)))
            if r.up.cc_status != 200:
                return httpx.Response(r.up.cc_status, json={"error": {"message": "OAuth token has expired"}})
            if request.url.path.endswith("count_tokens"):
                return httpx.Response(200, json={"input_tokens": 42})
            return sse_response(STREAM)
        return httpx.Response(404, json={})
    r.up.handler = handler
    yield r
    await r.stop()


async def test_stream_cru_e_cota_pelo_uso_real(rig_cc: Rig):
    pid, chave = await rig_cc.person("bia")
    r = await rig_cc.client.post("/v1/messages", json=CORPO, headers={"x-api-key": chave, "anthropic-version": "2023-06-01", "anthropic-beta": "x-teste"})
    assert r.status_code == 200, r.text
    assert b"text_delta" in r.content and r.content == b"".join(STREAM)  # byte a byte
    caminho, corpo, h = rig_cc.up.cc[0]
    assert caminho == "/rt-cerebro-ia/v1/messages" and corpo["model"] == "sb-agente" and corpo["stream"] is True
    assert h["accept-encoding"] == "identity"  # bytes crus: nada compactado chega ao cliente
    assert h["x-api-key"] == "sk-router" and h["anthropic-beta"] == "x-teste" and chave not in json.dumps(h)
    u = await rig_cc.usage(chave)
    usado = json.dumps(u)
    # 100 + 50 + 20000/10 + 30 = 2180 (cache lido conta 1/10)
    assert "2180" in usado, usado


async def test_forte_e_nome_desconhecido(rig_cc: Rig):
    _, chave = await rig_cc.person("cai")
    r = await rig_cc.client.post("/v1/messages", json={**CORPO, "model": "agente-forte"}, headers={"x-api-key": chave})
    assert r.status_code == 200 and rig_cc.up.cc[-1][1]["model"] == "sb-forte"
    r = await rig_cc.client.post("/v1/messages", json={**CORPO, "model": "claude-opus-5-5"}, headers={"x-api-key": chave})
    assert r.status_code == 404 and r.json()["type"] == "error"


async def test_chave_invalida_e_bearer(rig_cc: Rig):
    r = await rig_cc.client.post("/v1/messages", json=CORPO, headers={"x-api-key": "sk-nada"})
    assert r.status_code == 401
    _, chave = await rig_cc.person("dan")
    r = await rig_cc.client.post("/v1/messages", json=CORPO, headers={"Authorization": f"Bearer {chave}"})
    assert r.status_code == 200


async def test_router_fora_vira_529_sem_cobrar_e_sem_vazar(rig_cc: Rig):
    _, chave = await rig_cc.person("eva")
    rig_cc.up.cc_status = 503
    r = await rig_cc.client.post("/v1/messages", json=CORPO, headers={"x-api-key": chave})
    assert r.status_code == 529 and "OAuth" not in r.text  # o 9Router do app passa para o próximo do combo (Qwen)


async def test_count_tokens(rig_cc: Rig):
    _, chave = await rig_cc.person("fia")
    r = await rig_cc.client.post("/v1/messages/count_tokens", json={"model": "agente", "messages": [{"role": "user", "content": "oi"}]}, headers={"x-api-key": chave})
    assert r.status_code == 200 and r.json()["input_tokens"] == 42


async def test_sem_config_responde_503(rig: Rig):
    _, chave = await rig.person("gil")
    r = await rig.client.post("/v1/messages", json=CORPO, headers={"x-api-key": chave})
    assert r.status_code == 503


async def test_display_updates_ganha_o_beta(rig_cc: Rig):
    _, chave = await rig_cc.person("hia")
    corpo = {**CORPO, "thinking": {"type": "adaptive", "display": "updates"}}
    r = await rig_cc.client.post("/v1/messages", json=corpo, headers={"x-api-key": chave})
    assert r.status_code == 200
    assert "thinking-display-updates-2026-08-18" in rig_cc.up.cc[-1][2]["anthropic-beta"]
