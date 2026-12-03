"""
Módulo de manipulação de dados estruturados (JSON), validação e regras de negócio.

Responsável por:
- Carregar o catálogo estruturado (catalogo.json)
- Interpretar itens adicionados por código do catálogo ou de forma avulsa
- Calcular subtotais, quantidades e aplicar regras condicionais (if/else)
  de desconto progressivo
- Montar o payload final normalizado para o motor de PDF e o banco SQLite
"""

import datetime
import json
import re
from pathlib import Path
from typing import Any, Optional

import config


def carregar_catalogo(catalogo_path: Path = config.CATALOGO_PATH) -> list[dict[str, Any]]:
    """Carrega a lista de produtos/serviços do arquivo JSON estruturado."""
    if not catalogo_path.exists():
        return []
    with open(catalogo_path, "r", encoding="utf-8") as f:
        dados = json.load(f)
    return dados if isinstance(dados, list) else []


def salvar_catalogo(catalogo: list[dict[str, Any]], catalogo_path: Path = config.CATALOGO_PATH) -> None:
    """Persiste a lista atualizada de produtos no arquivo catalogo.json."""
    with open(catalogo_path, "w", encoding="utf-8") as f:
        json.dump(catalogo, f, indent=2, ensure_ascii=False)


def adicionar_produto_lista(
    catalogo: list[dict[str, Any]],
    descricao: str,
    valor_unitario: float,
    un: str = "UN",
    ean: str = "",
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Adiciona um novo produto à lista de catálogo com código sequencial automático."""
    nova_lista = [dict(p) for p in catalogo]
    codigos_existentes = [
        int(str(p.get("codigo", "0")))
        for p in nova_lista
        if str(p.get("codigo", "")).isdigit()
    ]
    proximo_cod = (max(codigos_existentes) if codigos_existentes else 0) + 1
    codigo_str = f"{proximo_cod:02d}"

    novo_produto = {
        "codigo": codigo_str,
        "ean": ean.strip() or f"789000100{proximo_cod:04d}",
        "descricao": descricao.strip().upper(),
        "un": (un.strip() or "UN").upper()[:4],
        "valor_unitario": round(float(valor_unitario), 2),
    }
    nova_lista.append(novo_produto)
    return nova_lista, novo_produto


def editar_produto_lista(
    catalogo: list[dict[str, Any]],
    codigo: str,
    campo: str,
    novo_valor: Any,
) -> tuple[list[dict[str, Any]], Optional[dict[str, Any]]]:
    """Edita um campo (codigo, ean, descricao, valor_unitario ou un) na lista do catálogo."""
    nova_lista = [dict(p) for p in catalogo]
    cod_alvo = str(codigo).zfill(2)

    for produto in nova_lista:
        if str(produto.get("codigo", "")).zfill(2) == cod_alvo:
            if campo == "codigo":
                digitos = "".join(ch for ch in str(novo_valor) if ch.isdigit())
                if not digitos or len(digitos) > 3:
                    raise ValueError("O número do catálogo deve ter de 1 a 3 dígitos (ex.: 01, 15).")
                novo_cod = digitos.zfill(2)
                if novo_cod != cod_alvo and any(
                    str(p.get("codigo", "")).zfill(2) == novo_cod for p in nova_lista
                ):
                    raise ValueError(f"Já existe um produto cadastrado com o número {novo_cod}.")
                produto["codigo"] = novo_cod
                nova_lista.sort(
                    key=lambda p: int(str(p.get("codigo", "0"))) if str(p.get("codigo", "")).isdigit() else 9999
                )
            elif campo == "ean":
                produto["ean"] = str(novo_valor).strip()[:20]
            elif campo == "descricao":
                produto["descricao"] = str(novo_valor).strip().upper()
            elif campo == "valor_unitario":
                produto["valor_unitario"] = round(float(novo_valor), 2)
            elif campo == "un":
                produto["un"] = str(novo_valor).strip().upper()[:4]
            else:
                raise ValueError(f"Campo inválido: {campo}")
            return nova_lista, produto
    return nova_lista, None


def excluir_produto_lista(
    catalogo: list[dict[str, Any]],
    codigo: str,
) -> tuple[list[dict[str, Any]], Optional[dict[str, Any]]]:
    """Remove um produto da lista do catálogo pelo código."""
    cod_alvo = str(codigo).zfill(2)
    removido = None
    nova_lista = []
    for produto in catalogo:
        if removido is None and str(produto.get("codigo", "")).zfill(2) == cod_alvo:
            removido = produto
        else:
            nova_lista.append(produto)
    return nova_lista, removido


def adicionar_produto_catalogo(
    descricao: str,
    valor_unitario: float,
    un: str = "UN",
    ean: str = "",
    catalogo_path: Path = config.CATALOGO_PATH,
) -> dict[str, Any]:
    """Adiciona um novo produto ao catalogo.json com código sequencial automático."""
    catalogo = carregar_catalogo(catalogo_path)
    nova_lista, novo_produto = adicionar_produto_lista(catalogo, descricao, valor_unitario, un=un, ean=ean)
    salvar_catalogo(nova_lista, catalogo_path)
    return novo_produto


def editar_produto_catalogo(
    codigo: str,
    campo: str,
    novo_valor: Any,
    catalogo_path: Path = config.CATALOGO_PATH,
) -> Optional[dict[str, Any]]:
    """Edita um campo (codigo, ean, descricao, valor_unitario ou un) no catalogo.json."""
    catalogo = carregar_catalogo(catalogo_path)
    nova_lista, produto = editar_produto_lista(catalogo, codigo, campo, novo_valor)
    if produto is not None:
        salvar_catalogo(nova_lista, catalogo_path)
    return produto


def excluir_produto_catalogo(
    codigo: str,
    catalogo_path: Path = config.CATALOGO_PATH,
) -> Optional[dict[str, Any]]:
    """Remove um produto do catalogo.json pelo código."""
    catalogo = carregar_catalogo(catalogo_path)
    nova_lista, removido = excluir_produto_lista(catalogo, codigo)
    if removido is not None:
        salvar_catalogo(nova_lista, catalogo_path)
    return removido


def formatar_moeda(valor: float) -> str:
    """Formata um número float no padrão monetário brasileiro (ex.: 1.250,90)."""
    return f"{valor:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")


def formatar_qtd(valor: float) -> str:
    """Formata a quantidade com 3 casas decimais no padrão de orçamento (ex.: 2,000)."""
    return f"{valor:,.3f}".replace(",", "X").replace(".", ",").replace("X", ".")


def _parse_numero(texto: str) -> float:
    """Converte string numérica (aceitando vírgula ou ponto decimal) para float."""
    limpo = str(texto).strip().replace("R$", "").replace(" ", "")
    if "," in limpo and "." in limpo:
        limpo = limpo.replace(".", "").replace(",", ".")
    elif "," in limpo:
        limpo = limpo.replace(",", ".")
    return float(limpo)


def interpretar_entrada_item(
    texto: str,
    catalogo: list[dict[str, Any]],
) -> tuple[Optional[dict[str, Any]], Optional[str]]:
    """
    Converte uma mensagem de texto do usuário em um item estruturado.

    Formatos aceitos:
      1) Por código do catálogo:
         - "01 3"       -> código 01, quantidade 3
         - "01 x 3"     -> código 01, quantidade 3
         - "01"         -> código 01, quantidade 1
      2) Item avulso separado por ponto e vírgula (;):
         - "Descricao; qtde; valor_unitario"
         - "Descricao; qtde; UN; valor_unitario"
    """
    entrada = texto.strip()
    if not entrada:
        return None, "Envie um item válido ou clique em 'Gerar PDF'."

    # Modo 2: Item avulso com ";"
    if ";" in entrada:
        partes = [p.strip() for p in entrada.split(";")]
        if len(partes) == 3:
            descricao, qtde_raw, valor_raw = partes
            unidade = "UN"
        elif len(partes) == 4:
            descricao, qtde_raw, unidade, valor_raw = partes
            unidade = (unidade or "UN").upper()[:4]
        else:
            return (
                None,
                "Formato avulso inválido. Use:\n`Descricao; qtde; valor_unitario`\n"
                "Ex.: `Cabo Cat6 305m; 2; 450,00`",
            )

        if not descricao:
            return None, "A descrição do item não pode ficar vazia."

        try:
            qtde = _parse_numero(qtde_raw)
            valor_unit = _parse_numero(valor_raw)
        except ValueError:
            return None, "Quantidade ou valor unitário inválido. Use números (ex.: `2` e `49,90`)."

        if qtde <= 0 or valor_unit < 0:
            return None, "A quantidade deve ser maior que zero e o valor não pode ser negativo."

        return (
            {
                "codigo": "AVULSO",
                "descricao": descricao.upper(),
                "qtde": qtde,
                "un": unidade,
                "valor_unitario": valor_unit,
            },
            None,
        )

    # Modo 1: Código do catálogo (ex.: "01", "01 5", "1 x 2")
    match = re.match(r"^(\d{1,3})(?:\s*[xX*]?\s*([\d.,]+))?$", entrada)
    if match:
        codigo_dig = match.group(1).zfill(2)
        qtde_str = match.group(2) or "1"

        try:
            qtde = _parse_numero(qtde_str)
        except ValueError:
            return None, "Quantidade inválida. Exemplo: `01 3`."

        if qtde <= 0:
            return None, "A quantidade deve ser maior que zero."

        produto = next((p for p in catalogo if str(p.get("codigo", "")).zfill(2) == codigo_dig), None)
        if not produto:
            return None, f"Código `{codigo_dig}` não encontrado no catálogo. Use /catalogo para ver os códigos."

        return (
            {
                "codigo": produto.get("ean", codigo_dig),
                "descricao": str(produto["descricao"]),
                "qtde": qtde,
                "un": str(produto.get("un", "UN")).upper(),
                "valor_unitario": float(produto["valor_unitario"]),
            },
            None,
        )

    return (
        None,
        "Não entendi esse formato.\n"
        "• Do catálogo: `01 3` (código + quantidade)\n"
        "• Item avulso: `Switch 8 Portas; 2; 149,90`",
    )


def calcular_desconto_progressivo(subtotal: float) -> tuple[float, float, str]:
    """
    Aplica lógica condicional (if/else) de desconto automático para pedidos atacado.

    Retorna: (percentual_desconto, valor_desconto, regra_aplicada)
    """
    if subtotal >= config.DESCONTO_ATACADO_MIN:
        pct = config.DESCONTO_ATACADO_PCT
        regra = f"Desconto Atacado ({pct:.0f}% para pedidos a partir de R$ {formatar_moeda(config.DESCONTO_ATACADO_MIN)})"
    else:
        pct = 0.0
        regra = "Sem desconto aplicado"

    valor_desconto = round(subtotal * (pct / 100.0), 2)
    return pct, valor_desconto, regra


def montar_orcamento(
    numero: str,
    cliente: dict[str, Any],
    itens_brutos: list[dict[str, Any]],
    empresa: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """
    Processa e transforma dados da empresa + cliente + itens em um dicionário completo
    pronto para o motor de PDF, persistência SQLite e resumo de notificações.
    """
    if not itens_brutos:
        raise ValueError("Não é possível gerar um orçamento sem itens.")

    itens_formatados: list[dict[str, str]] = []
    qtd_total = 0.0
    subtotal = 0.0

    for idx, item in enumerate(itens_brutos, start=1):
        qtde = float(item["qtde"])
        valor_unit = float(item["valor_unitario"])
        valor_item = round(qtde * valor_unit, 2)

        qtd_total += qtde
        subtotal += valor_item

        itens_formatados.append(
            {
                "item": f"{idx:03d}",
                "codigo": str(item.get("codigo", "")),
                "descricao": str(item.get("descricao", "")).strip(),
                "qtde": formatar_qtd(qtde),
                "un": str(item.get("un", "UN")).upper(),
                "valor_unitario": formatar_moeda(valor_unit),
                "valor_total": formatar_moeda(valor_item),
            }
        )

    subtotal = round(subtotal, 2)
    desconto_pct, valor_desconto, regra_desconto = calcular_desconto_progressivo(subtotal)
    valor_total = round(subtotal - valor_desconto, 2)

    emissao_data = datetime.datetime.now().strftime("%d/%m/%Y %H:%M:%S")
    dados_empresa = dict(config.EMPRESA_CONFIG) if empresa is None else {
        k: str(empresa.get(k, "")).strip() for k in config.EMPRESA_CONFIG
    }

    orcamento = {
        # Dados da empresa emissora (informados no chat ou padrão)
        **dados_empresa,
        # Metadados do documento
        "orcamento_num": numero,
        "emissao_data": emissao_data,
        "doc_titulo": "Comprovante de ORÇAMENTO",
        "doc_subtitulo": "Este documento não tem validade fiscal",
        "pagina": "Página 1 de 1",
        # Dados do cliente (preenchidos via API ou manualmente)
        "cliente_nome": str(cliente.get("cliente_nome", "")).strip(),
        "cliente_bairro": str(cliente.get("cliente_bairro", "")).strip(),
        "cliente_end": str(cliente.get("cliente_end", "")).strip(),
        "cliente_cep": str(cliente.get("cliente_cep", "")).strip(),
        "cliente_cidade": str(cliente.get("cliente_cidade", "")).strip(),
        "cliente_fone": str(cliente.get("cliente_fone", "")).strip(),
        "cliente_email": str(cliente.get("cliente_email", "")).strip(),
        "cliente_cpf": str(cliente.get("cliente_cpf", "")).strip(),
        "cliente_ie": str(cliente.get("cliente_ie", "")).strip(),
        # Itens processados
        "itens": itens_formatados,
        # Totais formatados e numéricos
        "qtd_itens": str(len(itens_formatados)),
        "qtd_total_itens": formatar_qtd(qtd_total),
        "subtotal_num": subtotal,
        "subtotal_rs": formatar_moeda(subtotal),
        "desconto_pct": desconto_pct,
        "desconto_num": valor_desconto,
        "desconto_rs": formatar_moeda(valor_desconto),
        "regra_desconto": regra_desconto,
        "valor_total_num": valor_total,
        "valor_total_rs": formatar_moeda(valor_total),
    }

    return orcamento
