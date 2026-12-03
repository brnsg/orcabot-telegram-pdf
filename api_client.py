"""
Módulo de comunicação em rede com APIs externas via HTTPS.

Integrações implementadas com fallback automático de resiliência:
1. CNPJ: BrasilAPI (primário) -> ReceitaWS (fallback em caso de timeout/429/5xx)
2. CEP:  ViaCEP (primário) -> BrasilAPI CEP v2 (fallback em caso de falha)
3. Discord Webhook (notificação opcional de auditoria via JSON Embed)

Todas as requisições aplicam timeout explícito, validação de HTTP status_code
e tratamento de exceções de rede para evitar falhas silenciosas.
"""

import logging
import time
from typing import Any

import requests

import config

logger = logging.getLogger(__name__)

HEADERS_PADRAO = {
    "User-Agent": "OrcaBot-Automation/1.0 (+https://github.com)",
    "Accept": "application/json",
}


def _somente_digitos(texto: str) -> str:
    return "".join(ch for ch in str(texto) if ch.isdigit())


def _formatar_cnpj(digitos: str) -> str:
    if len(digitos) != 14:
        return digitos
    return f"{digitos[:2]}.{digitos[2:5]}.{digitos[5:8]}/{digitos[8:12]}-{digitos[12:]}"


def _formatar_cep(digitos: str) -> str:
    if len(digitos) != 8:
        return digitos
    return f"{digitos[:5]}-{digitos[5:]}"


def _consultar_cnpj_brasilapi(digitos: str) -> dict[str, Any]:
    """Consulta CNPJ na BrasilAPI (serviço primário)."""
    url = f"https://brasilapi.com.br/api/cnpj/v1/{digitos}"
    resp = requests.get(url, headers=HEADERS_PADRAO, timeout=config.API_TIMEOUT_SECONDS)

    if resp.status_code == 200:
        payload = resp.json()
        logradouro = " ".join(
            parte
            for parte in [
                payload.get("descricao_tipo_de_logradouro", ""),
                payload.get("logradouro", ""),
            ]
            if parte
        ).strip()
        numero = str(payload.get("numero", "")).strip()
        endereco = f"{logradouro}, {numero}".strip(", ") if logradouro else ""

        municipio = str(payload.get("municipio", "")).strip()
        uf = str(payload.get("uf", "")).strip()
        cidade_uf = f"{municipio}/{uf}" if municipio and uf else municipio

        cep_limpo = _somente_digitos(payload.get("cep", ""))
        fone = str(payload.get("ddd_telefone_1", "")).strip()

        return {
            "ok": True,
            "origem_api": "BrasilAPI (CNPJ)",
            "dados": {
                "cliente_nome": (
                    payload.get("razao_social") or payload.get("nome_fantasia") or ""
                ).strip(),
                "cliente_cpf": _formatar_cnpj(digitos),
                "cliente_end": endereco,
                "cliente_bairro": str(payload.get("bairro", "")).strip(),
                "cliente_cep": _formatar_cep(cep_limpo),
                "cliente_cidade": cidade_uf,
                "cliente_fone": fone,
                "cliente_email": str(payload.get("email") or "").strip(),
                "cliente_ie": "",
            },
        }

    return {"ok": False, "status_code": resp.status_code, "erro": f"BrasilAPI retornou HTTP {resp.status_code}"}


def _consultar_cnpj_receitaws(digitos: str) -> dict[str, Any]:
    """Fallback de resiliência para consulta de CNPJ via ReceitaWS."""
    url = f"https://receitaws.com.br/v1/cnpj/{digitos}"
    resp = requests.get(url, headers=HEADERS_PADRAO, timeout=config.API_TIMEOUT_SECONDS)

    if resp.status_code == 200:
        payload = resp.json()
        if payload.get("status") == "ERROR":
            return {"ok": False, "status_code": 404, "erro": payload.get("message", "CNPJ não encontrado.")}

        logradouro = str(payload.get("logradouro", "")).strip()
        numero = str(payload.get("numero", "")).strip()
        endereco = f"{logradouro}, {numero}".strip(", ") if logradouro else ""

        municipio = str(payload.get("municipio", "")).strip()
        uf = str(payload.get("uf", "")).strip()
        cidade_uf = f"{municipio}/{uf}" if municipio and uf else municipio

        cep_limpo = _somente_digitos(payload.get("cep", ""))

        return {
            "ok": True,
            "origem_api": "ReceitaWS (Fallback)",
            "dados": {
                "cliente_nome": (payload.get("nome") or payload.get("fantasia") or "").strip(),
                "cliente_cpf": _formatar_cnpj(digitos),
                "cliente_end": endereco,
                "cliente_bairro": str(payload.get("bairro", "")).strip(),
                "cliente_cep": _formatar_cep(cep_limpo),
                "cliente_cidade": cidade_uf,
                "cliente_fone": str(payload.get("telefone", "")).strip(),
                "cliente_email": str(payload.get("email") or "").strip(),
                "cliente_ie": "",
            },
        }

    return {"ok": False, "status_code": resp.status_code, "erro": f"ReceitaWS retornou HTTP {resp.status_code}"}


def consultar_cnpj(cnpj_bruto: str) -> dict[str, Any]:
    """
    Consulta dados cadastrais de uma empresa pelo CNPJ com fallback automático:
    1) Tenta primeiro a BrasilAPI.
    2) Em caso de falha de rede, timeout, HTTP 429 ou 5xx, aciona o ReceitaWS.
    """
    digitos = _somente_digitos(cnpj_bruto)
    if len(digitos) != 14:
        return {"ok": False, "erro": "CNPJ inválido: informe exatamente 14 dígitos."}

    logger.info("Consultando CNPJ %s (primário: BrasilAPI)", digitos)
    try:
        res = _consultar_cnpj_brasilapi(digitos)
        if res["ok"]:
            return res
        if res.get("status_code") in (400, 404):
            return {"ok": False, "erro": f"CNPJ não encontrado na Receita/BrasilAPI (HTTP {res['status_code']})."}
        logger.warning("BrasilAPI CNPJ falhou (%s). Acionando fallback ReceitaWS...", res.get("erro"))
    except (requests.RequestException, ValueError) as exc:
        logger.warning("Exceção na BrasilAPI CNPJ (%s). Acionando fallback ReceitaWS...", exc)

    try:
        res_fb = _consultar_cnpj_receitaws(digitos)
        if res_fb["ok"]:
            return res_fb
        return {"ok": False, "erro": res_fb.get("erro", "Falha ao consultar CNPJ.")}
    except requests.Timeout:
        logger.error("Timeout ao consultar CNPJ em ambos os provedores.")
        return {"ok": False, "erro": "Tempo limite excedido ao consultar APIs de CNPJ (timeout)."}
    except (requests.RequestException, ValueError) as exc:
        logger.error("Erro no fallback ReceitaWS: %s", exc)
        return {"ok": False, "erro": f"Falha de rede ao consultar CNPJ: {exc}"}


def _consultar_cep_viacep(digitos: str) -> dict[str, Any]:
    """Busca endereço pelo CEP usando o ViaCEP (primário)."""
    url = f"https://viacep.com.br/ws/{digitos}/json/"
    resp = requests.get(url, headers=HEADERS_PADRAO, timeout=config.API_TIMEOUT_SECONDS)

    if resp.status_code == 200:
        payload = resp.json()
        if payload.get("erro"):
            return {"ok": False, "status_code": 404, "erro": "CEP não encontrado no ViaCEP."}

        cidade = str(payload.get("localidade", "")).strip()
        uf = str(payload.get("uf", "")).strip()
        return {
            "ok": True,
            "origem_api": "ViaCEP",
            "dados": {
                "cliente_end": str(payload.get("logradouro", "")).strip(),
                "cliente_bairro": str(payload.get("bairro", "")).strip(),
                "cliente_cep": _formatar_cep(digitos),
                "cliente_cidade": f"{cidade}/{uf}" if cidade and uf else cidade,
            },
        }

    return {"ok": False, "status_code": resp.status_code, "erro": f"ViaCEP retornou HTTP {resp.status_code}"}


def _consultar_cep_brasilapi(digitos: str) -> dict[str, Any]:
    """Fallback de resiliência: busca endereço pelo CEP na BrasilAPI v2."""
    url = f"https://brasilapi.com.br/api/cep/v2/{digitos}"
    resp = requests.get(url, headers=HEADERS_PADRAO, timeout=config.API_TIMEOUT_SECONDS)

    if resp.status_code == 200:
        payload = resp.json()
        cidade = str(payload.get("city", "")).strip()
        uf = str(payload.get("state", "")).strip()
        return {
            "ok": True,
            "origem_api": "BrasilAPI (Fallback)",
            "dados": {
                "cliente_end": str(payload.get("street", "")).strip(),
                "cliente_bairro": str(payload.get("neighborhood", "")).strip(),
                "cliente_cep": _formatar_cep(digitos),
                "cliente_cidade": f"{cidade}/{uf}" if cidade and uf else cidade,
            },
        }

    return {"ok": False, "status_code": resp.status_code, "erro": f"BrasilAPI retornou HTTP {resp.status_code}"}


def consultar_cep(cep_bruto: str) -> dict[str, Any]:
    """
    Consulta um CEP com resiliência automática:
    1) Tenta primeiro o ViaCEP.
    2) Em caso de erro de rede, timeout ou falha HTTP, aciona a BrasilAPI v2.
    """
    digitos = _somente_digitos(cep_bruto)
    if len(digitos) != 8:
        return {"ok": False, "erro": "CEP inválido: informe exatamente 8 dígitos."}

    logger.info("Consultando CEP %s (primário: ViaCEP)", digitos)
    try:
        res_primario = _consultar_cep_viacep(digitos)
        if res_primario["ok"]:
            return res_primario
        logger.warning("ViaCEP não retornou CEP (%s). Tentando fallback BrasilAPI...", res_primario.get("erro"))
    except (requests.RequestException, ValueError) as exc:
        logger.warning("Exceção no ViaCEP (%s). Acionando fallback BrasilAPI...", exc)

    try:
        res_fallback = _consultar_cep_brasilapi(digitos)
        if res_fallback["ok"]:
            return res_fallback
        return {"ok": False, "erro": "CEP não encontrado nos serviços ViaCEP e BrasilAPI."}
    except requests.Timeout:
        logger.error("Timeout também no fallback BrasilAPI.")
        return {"ok": False, "erro": "Timeout ao consultar serviços de CEP (ViaCEP e BrasilAPI)."}
    except (requests.RequestException, ValueError) as exc:
        logger.error("Erro no fallback BrasilAPI: %s", exc)
        return {"ok": False, "erro": f"Falha de rede ao consultar CEP: {exc}"}


def verificar_saude_apis() -> list[dict[str, Any]]:
    """
    Testa a disponibilidade e a latência (em ms) das APIs externas integradas.
    Usado pelo comando /status do Telegram.
    """
    alvos = [
        ("ViaCEP (CEP)", "https://viacep.com.br/ws/96015000/json/"),
        ("BrasilAPI (HTTPS)", "https://brasilapi.com.br/api/banks/v1"),
    ]
    resultados: list[dict[str, Any]] = []

    for nome, url in alvos:
        inicio = time.perf_counter()
        try:
            resp = requests.get(url, headers=HEADERS_PADRAO, timeout=config.API_TIMEOUT_SECONDS)
            latencia_ms = round((time.perf_counter() - inicio) * 1000)
            resultados.append(
                {
                    "servico": nome,
                    "ok": resp.status_code == 200,
                    "status_code": resp.status_code,
                    "latencia_ms": latencia_ms,
                }
            )
        except requests.RequestException as exc:
            latencia_ms = round((time.perf_counter() - inicio) * 1000)
            resultados.append(
                {
                    "servico": nome,
                    "ok": False,
                    "status_code": None,
                    "latencia_ms": latencia_ms,
                    "erro": type(exc).__name__,
                }
            )

    return resultados


def enviar_notificacao_discord(orcamento: dict[str, Any]) -> dict[str, Any]:
    """
    Envia um Embed JSON para um Discord Webhook (integração opcional de auditoria).
    Nunca lança exceção não tratada para não interromper a entrega no Telegram.
    """
    if not config.DISCORD_WEBHOOK_URL:
        return {"enviado": False, "motivo": "DISCORD_WEBHOOK_URL não configurada"}

    desconto_txt = (
        f"{orcamento['desconto_pct']:.0f}% (-R$ {orcamento['desconto_rs']})"
        if orcamento.get("desconto_pct", 0) > 0
        else "Sem desconto"
    )

    payload = {
        "username": "OrçaBot • Auditoria",
        "embeds": [
            {
                "title": f"Novo Orçamento Emitido #{orcamento['orcamento_num']}",
                "color": 3066993,
                "fields": [
                    {"name": "Cliente", "value": orcamento.get("cliente_nome") or "Consumidor", "inline": True},
                    {"name": "CPF/CNPJ", "value": orcamento.get("cliente_cpf") or "Não informado", "inline": True},
                    {"name": "Qtd. de Itens", "value": str(orcamento.get("qtd_itens", "0")), "inline": True},
                    {"name": "Subtotal", "value": f"R$ {orcamento.get('subtotal_rs', '0,00')}", "inline": True},
                    {"name": "Desconto Aplicado", "value": desconto_txt, "inline": True},
                    {"name": "Valor Total", "value": f"**R$ {orcamento.get('valor_total_rs', '0,00')}**", "inline": True},
                ],
                "footer": {"text": f"Emissão: {orcamento.get('emissao_data', '')}"},
            }
        ],
    }

    try:
        resp = requests.post(
            config.DISCORD_WEBHOOK_URL,
            json=payload,
            timeout=config.API_TIMEOUT_SECONDS,
        )
        if resp.status_code in (200, 204):
            logger.info("Notificação enviada com sucesso para o Discord Webhook.")
            return {"enviado": True, "status_code": resp.status_code}

        logger.warning("Discord Webhook retornou HTTP %s.", resp.status_code)
        return {"enviado": False, "status_code": resp.status_code, "motivo": f"HTTP {resp.status_code}"}
    except requests.RequestException as exc:
        logger.error("Erro ao enviar notificação para o Discord: %s", exc)
        return {"enviado": False, "motivo": str(exc)}
