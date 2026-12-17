"""Formato Anthropic (/v1/messages) para o harness do Claude Code no Cérebro Pro (spec 110).

Mesma mecânica do Gesthor (`planejador.repassar`): o corpo vai CRU ao 9Router, com stream byte a byte, e o nome neutro que o
cliente pede vira o combo de lá. O 9Router é o da VM do Gesthor (onde a conta Claude mora; uma conta OAuth só pode morar num
9Router), alcançado por uma rota do Traefik de lá que só aceita o IP desta VPS.

Nomes neutros (o cliente nunca vê nome comercial): `agente` -> combo `sb-agente`, `agente-forte` -> `sb-forte`.
O Qwen não passa por aqui: o 9Router do app fala com ele pelo /v1/chat/completions de sempre.

Cota: o harness reenvia o prefixo inteiro a cada passo, quase todo em cache. Cobrar o cache cheio esgotaria a cota em poucas
tarefas; conta-se entrada nova + escrita de cache + 1/10 da leitura de cache + saída (a mesma proporção do preço).
"""
from __future__ import annotations

import asyncio
import json
import logging
import time

import httpx
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

from app.ctx import err
from app.dberr import DB_ERRORS
from app.ledger import Blocked

router = APIRouter()
log = logging.getLogger("uvicorn.error")

COMBOS = {"agente": "sb-agente", "agente-forte": "sb-forte"}
BETA_UPDATES = "thinking-display-updates-2026-08-18"
PASSA_VOLTA = {"content-type", "retry-after", "request-id", "anthropic-ratelimit-unified-status"}


def _erro(status: int, tipo: str, msg: str) -> JSONResponse:
    return JSONResponse({"type": "error", "error": {"type": tipo, "message": msg}}, status_code=status)


def _autenticar(request: Request):
    from app.proxy import _ctx, authenticate  # o bearer aceita x-api-key, que é como o harness manda a chave

    ctx = _ctx(request)
    return ctx, authenticate(ctx, request)


def estimar(body: dict) -> int:
    """Reserva: o prefixo quase todo vem do cache (1/10) + a saída, limitada."""
    n = len(json.dumps(body.get("system") or "", ensure_ascii=False)) + len(json.dumps(body.get("messages") or [], ensure_ascii=False))
    n += len(json.dumps(body.get("tools") or [], ensure_ascii=False))
    try:
        mx = int(body.get("max_tokens") or 8000)
    except (TypeError, ValueError):
        mx = 8000
    return n // 4 // 10 + min(mx, 8000) + 1


class Contador:
    """Lê o `usage` dos eventos SSE da Anthropic (message_start e message_delta) ou do JSON sem stream."""

    def __init__(self):
        self.entrada = self.cache_escrita = self.cache_leitura = self.saida = 0
        self.resto = b""
        self.real = False

    def _uso(self, u: dict | None, inicio: bool) -> None:
        if not isinstance(u, dict):
            return
        if inicio or u.get("input_tokens"):
            self.entrada = int(u.get("input_tokens") or self.entrada or 0)
            self.cache_escrita = int(u.get("cache_creation_input_tokens") or self.cache_escrita or 0)
            self.cache_leitura = int(u.get("cache_read_input_tokens") or self.cache_leitura or 0)
        if u.get("output_tokens") is not None:
            self.saida = int(u.get("output_tokens") or 0)

    def _obj(self, o) -> None:
        if not isinstance(o, dict):
            return
        t = o.get("type")
        if t == "message_start":
            self.real = True
            self._uso((o.get("message") or {}).get("usage"), True)
        elif t == "message_delta":
            self._uso(o.get("usage"), False)
        elif t == "message":
            self.real = True
            self._uso(o.get("usage"), True)

    def alimentar(self, pedaco: bytes, stream: bool) -> None:
        if not stream:
            self.resto += pedaco
            return
        self.resto += pedaco
        *linhas, self.resto = self.resto.split(b"\n")
        for ln in linhas:
            if ln.startswith(b"data:"):
                try:
                    self._obj(json.loads(ln[5:].strip() or b"null"))
                except ValueError:
                    pass

    def fim(self, stream: bool) -> None:
        if not stream and self.resto:
            try:
                self._obj(json.loads(self.resto))
            except ValueError:
                pass

    def total(self) -> int:
        return self.entrada + self.cache_escrita + self.cache_leitura // 10 + self.saida


async def _repassar(request: Request, caminho: str):
    ctx, p = _autenticar(request)
    s = ctx.s
    if not (s.claude_router_url and s.claude_router_key):
        return _erro(503, "api_error", "agente indisponível neste servidor")
    try:
        body = await request.json()
        assert isinstance(body, dict)
    except Exception:  # noqa: BLE001
        return _erro(400, "invalid_request_error", "JSON inválido")
    pedido = str(body.get("model") or "agente")
    combo = COMBOS.get(pedido) or COMBOS.get(pedido.rsplit("/", 1)[-1])
    if not combo:
        return _erro(404, "not_found_error", f"modelo {pedido} não existe")
    body["model"] = combo
    stream = bool(body.get("stream")) and caminho == "messages"

    res, limites, reserva = None, None, 0
    if p.kind == "person" and caminho == "messages":
        reserva = estimar(body)
        try:
            limites = ctx.ledger.limits(p.person_id)
            res = ctx.ledger.reserve(p.person_id, reserva)
        except Blocked as b:
            from app.proxy import _blocked, _log
            _log(ctx, p, "agente", 0, 0, 0, "blocked_" + b.window, limites)
            return _blocked(ctx, b)
        except DB_ERRORS:
            return _erro(503, "api_error", "banco de chaves indisponível")

    from app.proxy import _log

    def soltar(status: str) -> None:
        if res:
            ctx.ledger.release(res)
        if caminho == "messages":
            _log(ctx, p, "agente", 0, 0, 0, status, limites)

    # identity: os bytes vão crus ao cliente; stream compactado sem o cabeçalho chegaria ilegível (incidente da ponte, app 0.6.65)
    h = {"content-type": "application/json", "x-api-key": s.claude_router_key, "accept-encoding": "identity"}
    if "anthropic-version" in request.headers:
        h["anthropic-version"] = request.headers["anthropic-version"]
    h.setdefault("anthropic-version", "2023-06-01")
    # O 9Router do app (nó Anthropic com nome neutro) não repassa os betas do harness. O que o corpo usa precisa do beta certo,
    # senão a Anthropic recusa com 400 e o pedido cai no Qwen (medido em 17/12: `thinking.display: "updates"`).
    betas = {b.strip() for b in (request.headers.get("anthropic-beta") or "").split(",") if b.strip()}
    th = body.get("thinking")
    if isinstance(th, dict) and th.get("display") == "updates":
        betas.add(BETA_UPDATES)
    if betas:
        h["anthropic-beta"] = ",".join(sorted(betas))
    t0 = time.time()
    try:
        req = ctx.http.build_request("POST", s.claude_router_url.rstrip("/") + "/v1/" + caminho, json=body, headers=h,
                                     timeout=httpx.Timeout(900.0, connect=15.0))
        up = await ctx.http.send(req, stream=True)
    except httpx.HTTPError as e:
        soltar("upstream_error")
        log.info("agente combo=%s erro_conexao %.1fs %s", combo, time.time() - t0, str(e)[:120])
        return _erro(529, "overloaded_error", "agente indisponível agora")
    except asyncio.CancelledError:
        soltar("cancelled")
        raise
    volta = {k: v for k, v in up.headers.items() if k.lower() in PASSA_VOLTA}
    if up.status_code != 200:  # erro antes de qualquer dado: não cobra; o 9Router do app passa para o próximo do combo
        try:
            dado = await up.aread()
        finally:
            await up.aclose()
        soltar("upstream_error")
        log.info("agente combo=%s status=%s %.1fs %s", combo, up.status_code, time.time() - t0, dado[:160])
        status = up.status_code if up.status_code in (400, 413, 429) else 529
        return Response(dado if up.status_code in (400, 413) else json.dumps(err("agente indisponível agora", "overloaded_error", "upstream_error")).encode(),
                        status_code=status, media_type="application/json", headers={k: v for k, v in volta.items() if k != "content-type"})

    if caminho != "messages":  # count_tokens: resposta curta, sem cota
        try:
            dado = await up.aread()
        finally:
            await up.aclose()
        return Response(dado, status_code=200, media_type="application/json")

    cont = Contador()

    async def gen():
        completo = False
        try:
            async for c in up.aiter_raw():
                cont.alimentar(c, stream)
                yield c
            completo = True
        except httpx.HTTPError:
            if stream:
                yield b'event: error\ndata: {"type":"error","error":{"type":"overloaded_error","message":"conexao interrompida"}}\n\n'
        finally:  # roda também se o cliente desconectar: cobra só o que foi entregue
            cont.fim(stream)
            try:
                if not cont.real:
                    soltar("upstream_error" if completo else "cancelled")
                else:
                    t = cont.total()
                    if res:
                        ctx.ledger.commit(res, t)
                    _log(ctx, p, "agente", cont.entrada + cont.cache_escrita + cont.cache_leitura // 10, cont.saida, t,
                         "ok" if completo else "partial", limites)
                log.info("agente combo=%s ok %.1fs in=%s cache_w=%s cache_r=%s out=%s", combo, time.time() - t0, cont.entrada,
                         cont.cache_escrita, cont.cache_leitura, cont.saida)
            except Exception:  # noqa: BLE001  registro nunca derruba a resposta
                pass
            try:
                await asyncio.shield(up.aclose())
            except BaseException:  # noqa: BLE001
                pass

    return StreamingResponse(gen(), status_code=200, media_type=up.headers.get("content-type") or "text/event-stream", headers=volta)


@router.post("/v1/messages")
async def mensagens(request: Request):
    return await _repassar(request, "messages")


@router.post("/v1/messages/count_tokens")
async def contar(request: Request):
    return await _repassar(request, "messages/count_tokens")
