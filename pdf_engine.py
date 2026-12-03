"""
Motor de geração de PDF A4 de Comprovante de Orçamento usando PyMuPDF (fitz).

Baseado em desenho vetorial e posicionamento preciso de texto com:
- Quebra automática de linhas na coluna de descrição (wrap_text)
- Tabela zebrada (faixas alternadas cinza e branco) com altura dinâmica
- Suporte multiplataforma de fonte (usa Segoe UI Semibold no Windows e
  fallback automático para Helvetica Bold em Linux/macOS/Docker)
- Zero dados reais embutidos: toda configuração da empresa vem de config.py (.env)
"""

import os
from pathlib import Path
from typing import Any

import pymupdf as fitz

import config

WINDOWS_FONT_PATH = "C:/Windows/Fonts/seguisb.ttf"


def _resolve_font() -> tuple[str | None, str, fitz.Font]:
    """
    Retorna (fontfile, fontname, fitz.Font) de forma portável entre SOs.
    No Windows usa Segoe UI Semibold; em outros sistemas usa Helvetica Bold embutida.
    """
    if os.path.exists(WINDOWS_FONT_PATH):
        return WINDOWS_FONT_PATH, "seguisb", fitz.Font(fontfile=WINDOWS_FONT_PATH)
    return None, "hebo", fitz.Font("hebo")


def _insert_text(
    page: fitz.Page,
    point: fitz.Point,
    text: str,
    fontsize: float,
    fontfile: str | None,
    fontname: str,
    color: tuple[float, float, float] = (0, 0, 0),
) -> None:
    """Wrapper para inserir texto usando fonte externa (se disponível) ou embutida."""
    kwargs: dict[str, Any] = {
        "fontname": fontname,
        "fontsize": fontsize,
        "color": color,
    }
    if fontfile:
        kwargs["fontfile"] = fontfile
    page.insert_text(point, text, **kwargs)


def wrap_text(text: str, max_width: float, f_obj: fitz.Font, fontsize: float) -> list[str]:
    """Quebra o texto respeitando a largura máxima em pontos da fonte atual."""
    if not text:
        return [""]

    raw_lines = str(text).split("\n")
    final_lines: list[str] = []

    for raw in raw_lines:
        words = raw.split(" ")
        current_line = ""
        for word in words:
            if not word:
                continue
            test_line = f"{current_line} {word}".strip() if current_line else word
            if f_obj.text_length(test_line, fontsize=fontsize) <= max_width:
                current_line = test_line
            else:
                if current_line:
                    final_lines.append(current_line)
                if f_obj.text_length(word, fontsize=fontsize) <= max_width:
                    current_line = word
                else:
                    sub = ""
                    for ch in word:
                        if f_obj.text_length(sub + ch, fontsize=fontsize) <= max_width:
                            sub += ch
                        else:
                            if sub:
                                final_lines.append(sub)
                            sub = ch
                    current_line = sub
        if current_line:
            final_lines.append(current_line)

    return final_lines if final_lines else [""]


def _build_pdf_document(data: dict[str, Any]) -> fitz.Document:
    """Monta o documento PDF A4 em memória a partir do dicionário estruturado `data`."""
    doc = fitz.open()
    page = doc.new_page(width=595.32, height=841.92)
    fontfile, fontname, f_obj = _resolve_font()

    # Fundo branco da página A4
    page.draw_rect(fitz.Rect(0, 0, 595.32, 841.92), color=None, fill=(1, 1, 1))

    # ================= CABEÇALHO EMPRESA =================
    empresa_nome = str(data.get("empresa_nome", "")).strip()
    empresa_fone = str(data.get("empresa_fone", "")).strip()
    if empresa_nome and empresa_fone:
        empresa_str = f"{empresa_nome} - Fone: {empresa_fone}"
    else:
        empresa_str = empresa_nome or (f"Fone: {empresa_fone}" if empresa_fone else "")
    if empresa_str:
        w_emp = f_obj.text_length(empresa_str, fontsize=14.04)
        _insert_text(page, fitz.Point((595.32 - w_emp) / 2, 71.94), empresa_str, 14.04, fontfile, fontname)

    empresa_cnpj = str(data.get("empresa_cnpj", "")).strip()
    num_str = f"Número: {data.get('orcamento_num', '000000001')}  Emissão: {data.get('emissao_data', '')}"
    if empresa_cnpj:
        cnpj_str = f"CNPJ: {empresa_cnpj}"
        _insert_text(page, fitz.Point(120.0, 91.39), cnpj_str, 10.5, fontfile, fontname)
        _insert_text(page, fitz.Point(285.0, 91.39), num_str, 10.5, fontfile, fontname)
    else:
        w_num = f_obj.text_length(num_str, fontsize=10.5)
        _insert_text(page, fitz.Point((595.32 - w_num) / 2, 91.39), num_str, 10.5, fontfile, fontname)

    empresa_end = str(data.get("empresa_end", "")).strip()
    empresa_bairro = str(data.get("empresa_bairro", "")).strip()
    empresa_cidade = str(data.get("empresa_cidade", "")).strip()
    partes_end = []
    if empresa_end:
        partes_end.append(f"End.: {empresa_end}")
    if empresa_bairro and empresa_cidade:
        partes_end.append(f"Bairro: {empresa_bairro} - {empresa_cidade}")
    elif empresa_bairro:
        partes_end.append(f"Bairro: {empresa_bairro}")
    elif empresa_cidade:
        partes_end.append(empresa_cidade)
    if partes_end:
        _insert_text(page, fitz.Point(38.28, 118.0), "  ".join(partes_end), 10.5, fontfile, fontname)

    empresa_ie = str(data.get("empresa_ie", "")).strip()
    if empresa_ie:
        _insert_text(page, fitz.Point(458.04, 118.0), f"IE: {empresa_ie}", 10.5, fontfile, fontname)

    empresa_cep = str(data.get("empresa_cep", "")).strip()
    if empresa_cep:
        _insert_text(page, fitz.Point(38.28, 133.5), f"CEP: {empresa_cep}", 10.5, fontfile, fontname)

    # Divisor 1
    page.draw_line(fitz.Point(28.32, 139.2), fitz.Point(567.0, 139.2), color=(0, 0, 0), width=0.72)

    # Título e subtítulo do documento
    doc_tit = data.get("doc_titulo", "Comprovante de ORÇAMENTO")
    w_tit = f_obj.text_length(doc_tit, fontsize=12.0)
    _insert_text(page, fitz.Point((595.32 - w_tit) / 2, 153.5), doc_tit, 12.0, fontfile, fontname)

    doc_sub = data.get("doc_subtitulo", "Este documento não tem validade fiscal")
    w_sub = f_obj.text_length(doc_sub, fontsize=10.5)
    _insert_text(page, fitz.Point((595.32 - w_sub) / 2, 167.5), doc_sub, 10.5, fontfile, fontname)

    # Divisor 2
    page.draw_line(fitz.Point(28.32, 175.5), fitz.Point(567.0, 175.5), color=(0, 0, 0), width=0.72)

    # ================= DADOS DO CLIENTE =================
    fs_cli = 8.04
    # Linha 1
    _insert_text(page, fitz.Point(46.2, 187.0), "Cliente:", fs_cli, fontfile, fontname)
    if data.get("cliente_nome"):
        _insert_text(page, fitz.Point(82.0, 187.0), str(data["cliente_nome"])[:48], fs_cli, fontfile, fontname)

    _insert_text(page, fitz.Point(285.24, 187.0), "Bairro:", fs_cli, fontfile, fontname)
    if data.get("cliente_bairro"):
        _insert_text(page, fitz.Point(318.0, 187.0), str(data["cliente_bairro"])[:42], fs_cli, fontfile, fontname)

    # Linha 2
    _insert_text(page, fitz.Point(37.92, 201.0), "Endereço:", fs_cli, fontfile, fontname)
    if data.get("cliente_end"):
        _insert_text(page, fitz.Point(82.0, 201.0), str(data["cliente_end"])[:48], fs_cli, fontfile, fontname)

    _insert_text(page, fitz.Point(293.16, 201.0), "CEP:", fs_cli, fontfile, fontname)
    if data.get("cliente_cep"):
        _insert_text(page, fitz.Point(318.0, 201.0), str(data["cliente_cep"]), fs_cli, fontfile, fontname)

    # Linha 3
    _insert_text(page, fitz.Point(46.44, 215.0), "Cidade:", fs_cli, fontfile, fontname)
    if data.get("cliente_cidade"):
        _insert_text(page, fitz.Point(82.0, 215.0), str(data["cliente_cidade"])[:42], fs_cli, fontfile, fontname)

    _insert_text(page, fitz.Point(289.2, 215.0), "Fone:", fs_cli, fontfile, fontname)
    if data.get("cliente_fone"):
        _insert_text(page, fitz.Point(318.0, 215.0), str(data["cliente_fone"])[:22], fs_cli, fontfile, fontname)

    _insert_text(page, fitz.Point(413.51, 215.0), "E-mail:", fs_cli, fontfile, fontname)
    if data.get("cliente_email"):
        _insert_text(page, fitz.Point(445.0, 215.0), str(data["cliente_email"])[:28], fs_cli, fontfile, fontname)

    # Linha 4
    _insert_text(page, fitz.Point(36.0, 229.0), "CNPJ/CPF:", fs_cli, fontfile, fontname)
    if data.get("cliente_cpf"):
        _insert_text(page, fitz.Point(82.0, 229.0), str(data["cliente_cpf"]), fs_cli, fontfile, fontname)

    _insert_text(page, fitz.Point(267.12, 229.0), "Insc. Estad.:", fs_cli, fontfile, fontname)
    if data.get("cliente_ie"):
        _insert_text(page, fitz.Point(318.0, 229.0), str(data["cliente_ie"]), fs_cli, fontfile, fontname)

    # Divisor 3
    page.draw_line(fitz.Point(28.32, 237.5), fitz.Point(567.0, 237.5), color=(0, 0, 0), width=0.72)

    # ================= CABEÇALHO DA TABELA DE PRODUTOS =================
    wp = f_obj.text_length("Produtos / Serviços", fontsize=12.0)
    _insert_text(page, fitz.Point((595.32 - wp) / 2, 252.5), "Produtos / Serviços", 12.0, fontfile, fontname)

    _insert_text(page, fitz.Point(37.92, 267.5), "Item", 9.5, fontfile, fontname)
    _insert_text(page, fitz.Point(75.0, 267.5), "Código", 9.5, fontfile, fontname)
    _insert_text(page, fitz.Point(145.0, 267.5), "Descrição", 9.5, fontfile, fontname)
    _insert_text(page, fitz.Point(325.0, 267.5), "Qtde Un", 9.5, fontfile, fontname)
    _insert_text(page, fitz.Point(398.0, 267.5), "Valor Unit.", 9.5, fontfile, fontname)
    _insert_text(page, fitz.Point(499.89, 267.5), "Valor Total", 9.5, fontfile, fontname)

    page.draw_line(fitz.Point(28.32, 271.0), fitz.Point(567.0, 271.0), color=(0, 0, 0), width=0.72)

    # ================= LINHAS DE PRODUTOS =================
    current_y = 271.0
    grey_fill = (0.90, 0.90, 0.90)
    items = data.get("itens", [])

    for idx, item in enumerate(items):
        desc = str(item.get("descricao", "")).strip()
        desc_lines = wrap_text(desc, 172.0, f_obj, 8.04)
        num_lines = len(desc_lines)

        line_spacing = 11.0
        row_height = 21.0 if num_lines <= 1 else 21.0 + (num_lines - 1) * line_spacing + 2.0
        row_bottom = current_y + row_height

        # Faixa zebrada alternada
        if idx % 2 == 0:
            page.draw_rect(fitz.Rect(28.32, current_y, 567.0, row_bottom), color=None, fill=grey_fill)

        # Borda inferior da linha
        page.draw_line(fitz.Point(28.32, row_bottom), fitz.Point(567.0, row_bottom), color=(0, 0, 0), width=0.24)

        base_y1 = current_y + 13.5

        item_str = str(item.get("item") or f"{idx + 1:03d}")
        _insert_text(page, fitz.Point(40.44, base_y1), item_str, 8.04, fontfile, fontname)

        _insert_text(page, fitz.Point(71.28, base_y1), str(item.get("codigo", ""))[:14], 8.04, fontfile, fontname)

        for l_idx, d_line in enumerate(desc_lines):
            _insert_text(page, fitz.Point(145.0, base_y1 + (l_idx * line_spacing)), d_line, 8.04, fontfile, fontname)

        qtde_un_str = f"{str(item.get('qtde', '')).strip()} {str(item.get('un', '')).strip()}".strip()
        _insert_text(page, fitz.Point(325.0, base_y1), qtde_un_str, 8.04, fontfile, fontname)

        # Valor unitário alinhado à direita
        unit_str = str(item.get("valor_unitario", "")).strip()
        w_u = f_obj.text_length(unit_str, fontsize=8.04)
        _insert_text(page, fitz.Point(448.0 - w_u, base_y1), unit_str, 8.04, fontfile, fontname)

        # Valor total alinhado à direita
        tot_str = str(item.get("valor_total", "")).strip()
        w_tot = f_obj.text_length(tot_str, fontsize=8.04)
        _insert_text(page, fitz.Point(552.38 - w_tot, base_y1), tot_str, 8.04, fontfile, fontname)

        current_y = row_bottom

    # ================= TOTAIS E RODAPÉ =================
    y_cursor = current_y + 13.0

    _insert_text(page, fitz.Point(395.0, y_cursor), "Qtd. de itens:", 9.0, fontfile, fontname)
    q_itens_str = str(data.get("qtd_itens", len(items)))
    w_qi = f_obj.text_length(q_itens_str, fontsize=9.0)
    _insert_text(page, fitz.Point(552.18 - w_qi, y_cursor), q_itens_str, 9.0, fontfile, fontname)

    y_cursor += 12.0
    _insert_text(page, fitz.Point(374.0, y_cursor), "Qtd. total de itens:", 9.0, fontfile, fontname)
    q_tot_str = str(data.get("qtd_total_itens", ""))
    w_qt = f_obj.text_length(q_tot_str, fontsize=9.0)
    _insert_text(page, fitz.Point(552.18 - w_qt, y_cursor), q_tot_str, 9.0, fontfile, fontname)

    # Exibe subtotal e desconto quando a regra condicional aplicar desconto > 0%
    if float(data.get("desconto_pct", 0.0)) > 0:
        y_cursor += 12.0
        _insert_text(page, fitz.Point(395.0, y_cursor), "Subtotal R$:", 9.0, fontfile, fontname)
        sub_str = str(data.get("subtotal_rs", "0,00"))
        w_sub_val = f_obj.text_length(sub_str, fontsize=9.0)
        _insert_text(page, fitz.Point(552.18 - w_sub_val, y_cursor), sub_str, 9.0, fontfile, fontname)

        y_cursor += 12.0
        desc_label = f"Desconto ({float(data['desconto_pct']):.0f}%):"
        _insert_text(page, fitz.Point(385.0, y_cursor), desc_label, 9.0, fontfile, fontname, color=(0.0, 0.45, 0.15))
        desc_val_str = f"-{data.get('desconto_rs', '0,00')}"
        w_desc_val = f_obj.text_length(desc_val_str, fontsize=9.0)
        _insert_text(
            page,
            fitz.Point(552.18 - w_desc_val, y_cursor),
            desc_val_str,
            9.0,
            fontfile,
            fontname,
            color=(0.0, 0.45, 0.15),
        )

    # Operador / PDV à esquerda e Valor Total à direita
    y_total = y_cursor + 18.0
    operador_val = str(data.get("operador", "")).strip()
    if operador_val:
        _insert_text(page, fitz.Point(37.80, y_total), f"Operador.: {operador_val}", 9.0, fontfile, fontname)

    pdv_val = str(data.get("pdv", "")).strip()
    if pdv_val:
        _insert_text(page, fitz.Point(250.0, y_total), f"PDV: {pdv_val}", 9.0, fontfile, fontname)

    _insert_text(page, fitz.Point(378.0, y_total), "Valor total R$:", 12.0, fontfile, fontname)
    val_tot_str = str(data.get("valor_total_rs", "0,00")).strip()
    w_vt = f_obj.text_length(val_tot_str, fontsize=12.0)
    _insert_text(page, fitz.Point(552.18 - w_vt, y_total), val_tot_str, 12.0, fontfile, fontname)

    # Regra de desconto no rodapé (quando aplicada)
    if data.get("regra_desconto") and float(data.get("desconto_pct", 0.0)) > 0:
        _insert_text(
            page,
            fitz.Point(37.80, y_total + 16.0),
            f"Obs.: {data['regra_desconto']}",
            8.0,
            fontfile,
            fontname,
            color=(0.25, 0.25, 0.25),
        )

    # Rodapé da página
    _insert_text(page, fitz.Point(491.40, 812.34), data.get("pagina", "Página 1 de 1"), 9.96, fontfile, fontname)

    return doc


def generate_pdf_bytes(data: dict[str, Any]) -> bytes:
    """
    Gera o PDF A4 100% em memória RAM (sem gravar arquivo no disco).
    Ideal para envio direto ao Telegram e armazenamento em nuvem via file_id.
    """
    doc = _build_pdf_document(data)
    try:
        return doc.tobytes(deflate=True)
    finally:
        doc.close()


def generate_pdf(data: dict[str, Any], output_path: str | Path) -> str:
    """
    Gera e salva o arquivo PDF A4 de orçamento em disco (útil para testes/exportação).
    """
    output_path = str(output_path)
    Path(output_path).parent.mkdir(parents=True, exist_ok=True)
    doc = _build_pdf_document(data)
    try:
        doc.save(output_path)
    finally:
        doc.close()
    return output_path
