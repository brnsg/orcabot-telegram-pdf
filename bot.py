"""
Ponto de entrada principal do OrçaBot (Bot do Telegram para Orçamentos em PDF).

Fluxo principal (Gatilho -> Enriquecimento em Rede -> Regras -> PDF -> Entrega):
  1. Recebe comandos no Telegram via Long Polling autenticado por TELEGRAM_BOT_TOKEN.
  2. Valida controle de acesso via ALLOWED_USER_IDS (.env).
  3. Enriquecimento automático do cliente consultando BrasilAPI (CNPJ/CEP) com
     fallback automático para ViaCEP em caso de falha.
  4. Processa itens do catálogo JSON ou avulsos e aplica desconto progressivo.
  5. Gera o comprovante de orçamento em PDF A4 (PyMuPDF), persiste no SQLite,
     envia o PDF no Telegram e dispara log opcional em Webhook do Discord.
"""

import asyncio
import html
import io
import logging
import sys
import warnings
from typing import Any

from telegram import BotCommand, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    filters,
)
from telegram.warnings import PTBUserWarning

import api_client
import calculator
import config
import database
import pdf_engine

warnings.filterwarnings("ignore", category=PTBUserWarning)

# Estados da conversa do comando /novo
ESTADO_EMPRESA_NOVO = 0
ESTADO_DOCUMENTO = 1
ESTADO_NOME_CLIENTE = 2
ESTADO_ITENS = 3
ESTADO_EDITAR_ITEM = 4
ESTADO_NOVO_CAT_NOVO = 5
ESTADO_NOVO_CAT_EDITAR = 6
ESTADO_EDITAR_CLIENTE = 7

# Estados da conversa de gerenciamento do catálogo (catalogo.json)
ESTADO_CAT_NOVO = 10
ESTADO_CAT_EDITAR_VALOR = 11

# Estados da conversa de configuração da empresa emissora (/empresa)
ESTADO_EMP_CNPJ = 20
ESTADO_EMP_CAMPO = 21

CAMPOS_EMPRESA = {
    "empresa_nome": "🏢 Nome / Razão Social",
    "empresa_cnpj": "🪪 CNPJ",
    "empresa_ie": "📄 Insc. Estadual (IE)",
    "empresa_fone": "📞 Telefone",
    "empresa_end": "🏠 Endereço",
    "empresa_bairro": "🏘️ Bairro",
    "empresa_cidade": "🌆 Cidade/UF",
    "empresa_cep": "📮 CEP",
    "operador": "👤 Operador",
    "pdv": "🖥️ PDV",
}

CAMPOS_CLIENTE = {
    "cliente_nome": "👤 Nome / Razão Social",
    "cliente_cpf": "🪪 CPF / CNPJ",
    "cliente_end": "🏠 Endereço",
    "cliente_bairro": "🏘️ Bairro",
    "cliente_cep": "📮 CEP",
    "cliente_cidade": "🌆 Cidade/UF",
    "cliente_fone": "📞 Telefone",
    "cliente_email": "📧 E-mail",
    "cliente_ie": "📄 Insc. Estadual",
}


def configurar_logs() -> None:
    """Configura logging estruturado para console e arquivo local."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
        handlers=[
            logging.StreamHandler(sys.stdout),
            logging.FileHandler(config.LOG_FILE_PATH, encoding="utf-8"),
        ],
    )
    # Reduz ruído de logs internos do httpx (polling do Telegram)
    logging.getLogger("httpx").setLevel(logging.WARNING)


logger = logging.getLogger("orcabot")


def _uid(update: Update) -> int:
    """Retorna o ID numérico da conta do Telegram para isolamento multi-usuário."""
    user = update.effective_user
    return int(user.id) if user else 0


def _obter_catalogo(user_id: int) -> list[dict[str, Any]]:
    return database.obter_catalogo_usuario(user_id)


def _adicionar_produto(user_id: int, descricao: str, valor_unitario: float, un: str = "UN") -> dict[str, Any]:
    atual = _obter_catalogo(user_id)
    nova_lista, novo = calculator.adicionar_produto_lista(atual, descricao, valor_unitario, un=un)
    database.salvar_catalogo_usuario(user_id, nova_lista)
    return novo


def _editar_produto(user_id: int, codigo: str, campo: str, novo_valor: Any) -> dict[str, Any] | None:
    atual = _obter_catalogo(user_id)
    nova_lista, atualizado = calculator.editar_produto_lista(atual, codigo, campo, novo_valor)
    if atualizado is not None:
        database.salvar_catalogo_usuario(user_id, nova_lista)
    return atualizado


def _excluir_produto(user_id: int, codigo: str) -> dict[str, Any] | None:
    atual = _obter_catalogo(user_id)
    nova_lista, removido = calculator.excluir_produto_lista(atual, codigo)
    if removido is not None:
        database.salvar_catalogo_usuario(user_id, nova_lista)
    return removido


def _usuario_autorizado(update: Update) -> bool:
    """
    Verifica se o usuário do Telegram tem permissão para operar o bot.
    Por padrão (ALLOWED_USER_IDS vazio), qualquer conta pode usar o bot com dados
    100% isolados pelo próprio telegram_user_id.
    """
    if not config.ALLOWED_USER_IDS:
        return True
    user = update.effective_user
    return bool(user and user.id in config.ALLOWED_USER_IDS)


async def _negar_acesso(update: Update) -> None:
    """Responde de forma clara quando um usuário não autorizado tenta acionar o bot."""
    user = update.effective_user
    user_id = user.id if user else "desconhecido"
    logger.warning("Acesso negado para usuário Telegram ID=%s", user_id)
    msg = (
        "🔒 <b>Acesso não autorizado.</b>\n"
        f"Seu Telegram ID (<code>{user_id}</code>) não está na lista "
        "<code>ALLOWED_USER_IDS</code> do arquivo <code>.env</code>."
    )
    if update.message:
        await update.message.reply_html(msg)
    elif update.callback_query:
        await update.callback_query.answer("Acesso não autorizado.", show_alert=True)


def _formatar_texto_catalogo(catalogo: list[dict[str, Any]]) -> str:
    """Monta a mensagem formatada em HTML com os itens disponíveis no catalogo.json."""
    if not catalogo:
        return "⚠️ O arquivo <code>catalogo.json</code> está vazio ou não foi encontrado."

    linhas = ["📋 <b>Catálogo de Produtos e Serviços</b>\n"]
    for item in catalogo:
        cod = html.escape(str(item["codigo"]).zfill(2))
        desc = html.escape(str(item["descricao"]))
        un = html.escape(str(item.get("un", "UN")))
        preco = calculator.formatar_moeda(float(item["valor_unitario"]))
        linhas.append(f"• <code>{cod}</code> — {desc}\n   R$ {preco} / {un}")

    linhas.append(
        "\n💡 <i>Durante um /novo orçamento, digite apenas</i> <code>01 3</code> "
        "<i>(código + quantidade) ou um item avulso:</i>\n"
        "<code>Descrição do item; 2; 95,50</code>"
    )
    return "\n".join(linhas)


def _teclado_documento() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("⏭️ Pular (preenchimento manual)", callback_data="pular_doc")],
            [InlineKeyboardButton("❌ Cancelar", callback_data="cancelar_fluxo")],
        ]
    )


def _teclado_nome_cliente() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("👤 Usar 'Consumidor Final'", callback_data="nome_consumidor")],
            [InlineKeyboardButton("❌ Cancelar", callback_data="cancelar_fluxo")],
        ]
    )


def _teclado_itens(tem_itens: bool) -> InlineKeyboardMarkup:
    botoes = [
        [
            InlineKeyboardButton("📋 Ver Catálogo", callback_data="mostrar_catalogo"),
            InlineKeyboardButton("⚙️ Editar Catálogo", callback_data="novo_cat_gerenciar"),
        ],
        [InlineKeyboardButton("👤 Editar Dados do Cliente", callback_data="cli_gerenciar")],
    ]
    if tem_itens:
        botoes.append([InlineKeyboardButton("✏️ Editar / Remover Itens do Orçamento", callback_data="gerenciar_itens")])
        botoes.append([InlineKeyboardButton("✅ Gerar PDF do Orçamento", callback_data="finalizar_pdf")])
    botoes.append([InlineKeyboardButton("❌ Cancelar", callback_data="cancelar_fluxo")])
    return InlineKeyboardMarkup(botoes)


def _formatar_cpf_cnpj_opcional(texto: str) -> str:
    """Formata automaticamente CPF (11 dígitos) ou CNPJ (14 dígitos) se aplicável."""
    digitos = "".join(ch for ch in texto if ch.isdigit())
    if len(digitos) == 11:
        return f"{digitos[:3]}.{digitos[3:6]}.{digitos[6:9]}-{digitos[9:]}"
    if len(digitos) == 14:
        return f"{digitos[:2]}.{digitos[2:5]}.{digitos[5:8]}/{digitos[8:12]}-{digitos[12:]}"
    return texto.strip()


def _montar_passo_opcionais_cliente(
    cliente: dict[str, Any],
    titulo: str = "✅ <b>Cliente definido!</b>",
) -> tuple[str, InlineKeyboardMarkup]:
    """
    Mostra o resumo do cliente e oferece botões rápidos (opcionais) apenas para
    CPF/CNPJ, Telefone e E-mail que ainda não estiverem preenchidos.
    """
    linhas = [titulo, ""]
    for chave in ("cliente_nome", "cliente_cpf", "cliente_end", "cliente_bairro", "cliente_cidade", "cliente_cep", "cliente_fone", "cliente_email", "cliente_ie"):
        val = str(cliente.get(chave, "")).strip()
        if val:
            linhas.append(f"• <b>{CAMPOS_CLIENTE[chave]}:</b> {html.escape(val)}")

    faltando_botoes: list[InlineKeyboardButton] = []
    if not str(cliente.get("cliente_cpf", "")).strip():
        faltando_botoes.append(InlineKeyboardButton("🪪 + CPF/CNPJ", callback_data="cli_opc_cliente_cpf"))
    if not str(cliente.get("cliente_fone", "")).strip():
        faltando_botoes.append(InlineKeyboardButton("📞 + Telefone", callback_data="cli_opc_cliente_fone"))
    if not str(cliente.get("cliente_email", "")).strip():
        faltando_botoes.append(InlineKeyboardButton("📧 + E-mail", callback_data="cli_opc_cliente_email"))
    if not str(cliente.get("cliente_ie", "")).strip():
        faltando_botoes.append(InlineKeyboardButton("📄 + Insc. Estad.", callback_data="cli_opc_cliente_ie"))

    botoes: list[list[InlineKeyboardButton]] = []
    if faltando_botoes:
        linhas.append(
            "\n📝 <b>Deseja adicionar algum dado opcional?</b> "
            "(clique abaixo ou avance direto para os itens)"
        )
        for i in range(0, len(faltando_botoes), 2):
            botoes.append(faltando_botoes[i : i + 2])
    else:
        linhas.append("\n✅ Todos os dados opcionais do cliente já estão preenchidos!")

    botoes.append([InlineKeyboardButton("✅ Avançar para Itens →", callback_data="voltar_itens")])
    botoes.append(
        [
            InlineKeyboardButton("✏️ Editar Outros Campos", callback_data="cli_gerenciar"),
            InlineKeyboardButton("❌ Cancelar", callback_data="cancelar_fluxo"),
        ]
    )
    return "\n".join(linhas), InlineKeyboardMarkup(botoes)


def _montar_view_cliente(cliente: dict[str, Any]) -> tuple[str, InlineKeyboardMarkup]:
    linhas = ["👤 <b>Dados do Cliente no Orçamento</b>\n"]
    for chave, rotulo in CAMPOS_CLIENTE.items():
        val = str(cliente.get(chave, "")).strip()
        exibir = html.escape(val) if val else "<i>(não informado)</i>"
        linhas.append(f"• <b>{rotulo}:</b> {exibir}")
    linhas.append("\nToque em qualquer campo abaixo para preencher ou alterar (envie <code>-</code> para limpar):")

    botoes = [
        [
            InlineKeyboardButton("👤 Nome", callback_data="cli_campo_cliente_nome"),
            InlineKeyboardButton("🪪 CPF/CNPJ", callback_data="cli_campo_cliente_cpf"),
        ],
        [
            InlineKeyboardButton("🏠 Endereço", callback_data="cli_campo_cliente_end"),
            InlineKeyboardButton("🏘️ Bairro", callback_data="cli_campo_cliente_bairro"),
        ],
        [
            InlineKeyboardButton("📮 CEP", callback_data="cli_campo_cliente_cep"),
            InlineKeyboardButton("🌆 Cidade/UF", callback_data="cli_campo_cliente_cidade"),
        ],
        [
            InlineKeyboardButton("📞 Telefone", callback_data="cli_campo_cliente_fone"),
            InlineKeyboardButton("📧 E-mail", callback_data="cli_campo_cliente_email"),
        ],
        [InlineKeyboardButton("📄 Insc. Estadual", callback_data="cli_campo_cliente_ie")],
        [InlineKeyboardButton("✅ Voltar aos Itens do Orçamento", callback_data="voltar_itens")],
    ]
    return "\n".join(linhas), InlineKeyboardMarkup(botoes)


def _montar_view_empresa(empresa: dict[str, str], modo_edicao: bool = False) -> tuple[str, InlineKeyboardMarkup]:
    linhas = ["🏢 <b>Dados da Empresa Emissora (Cabeçalho do PDF)</b>\n"]
    for chave, rotulo in CAMPOS_EMPRESA.items():
        val = str(empresa.get(chave, "")).strip()
        exibir = html.escape(val) if val else "<i>(em branco — não aparece no PDF)</i>"
        linhas.append(f"• <b>{rotulo}:</b> {exibir}")

    if not modo_edicao:
        linhas.append("\n<i>Todas as informações acima são usadas no cabeçalho/rodapé dos PDFs gerados.</i>")
        botoes = [
            [InlineKeyboardButton("🌐 Preencher via CNPJ (Automático)", callback_data="emp_cnpj_api")],
            [
                InlineKeyboardButton("✏️ Editar Campos", callback_data="emp_editar_menu"),
                InlineKeyboardButton("🧹 Limpar Tudo", callback_data="emp_limpar"),
            ],
            [InlineKeyboardButton("🏠 Menu Principal", callback_data="menu_principal")],
        ]
        return "\n".join(linhas), InlineKeyboardMarkup(botoes)

    linhas.append("\nToque no campo que deseja alterar (envie <code>-</code> para deixar em branco):")
    botoes = [
        [
            InlineKeyboardButton("🏢 Nome", callback_data="emp_campo_empresa_nome"),
            InlineKeyboardButton("🪪 CNPJ", callback_data="emp_campo_empresa_cnpj"),
        ],
        [
            InlineKeyboardButton("📄 IE", callback_data="emp_campo_empresa_ie"),
            InlineKeyboardButton("📞 Telefone", callback_data="emp_campo_empresa_fone"),
        ],
        [
            InlineKeyboardButton("🏠 Endereço", callback_data="emp_campo_empresa_end"),
            InlineKeyboardButton("🏘️ Bairro", callback_data="emp_campo_empresa_bairro"),
        ],
        [
            InlineKeyboardButton("🌆 Cidade/UF", callback_data="emp_campo_empresa_cidade"),
            InlineKeyboardButton("📮 CEP", callback_data="emp_campo_empresa_cep"),
        ],
        [
            InlineKeyboardButton("👤 Operador", callback_data="emp_campo_operador"),
            InlineKeyboardButton("🖥️ PDV", callback_data="emp_campo_pdv"),
        ],
        [InlineKeyboardButton("⬅️ Voltar", callback_data="menu_empresa")],
    ]
    return "\n".join(linhas), InlineKeyboardMarkup(botoes)


def _montar_resumo_parcial(itens: list[dict[str, Any]]) -> str:
    subtotal_parcial = sum(i["qtde"] * i["valor_unitario"] for i in itens)
    desc_pct, _, _ = calculator.calcular_desconto_progressivo(subtotal_parcial)
    dica_desc = (
        f"\n🎉 <i>Desconto atacado ativo: {desc_pct:.0f}%</i>"
        if desc_pct > 0
        else f"\n💡 <i>A partir de R$ {calculator.formatar_moeda(config.DESCONTO_ATACADO_MIN)} ganha {config.DESCONTO_ATACADO_PCT:.0f}% de desconto automático!</i>"
    )
    return (
        f"🧮 Subtotal parcial ({len(itens)} item(ns)): "
        f"<b>R$ {calculator.formatar_moeda(subtotal_parcial)}</b>"
        f"{dica_desc}"
    )


def _montar_view_remover_itens(itens: list[dict[str, Any]]) -> tuple[str, InlineKeyboardMarkup]:
    if not itens:
        return (
            "📭 <b>Seu orçamento está sem itens no momento.</b>\n\n"
            "Envie um código do catálogo (ex.: <code>01 2</code>) ou item avulso para adicionar.",
            _teclado_itens(False),
        )

    linhas = ["✏️ <b>Gerenciar Itens do Orçamento</b>\n", "Escolha editar ou remover qualquer item:\n"]
    botoes: list[list[InlineKeyboardButton]] = []

    for idx, item in enumerate(itens):
        val_item = item["qtde"] * item["valor_unitario"]
        linhas.append(
            f"<b>#{idx + 1}</b> — {html.escape(str(item['descricao']))}\n"
            f"   {calculator.formatar_qtd(item['qtde'])} {html.escape(item['un'])} × "
            f"R$ {calculator.formatar_moeda(item['valor_unitario'])} = R$ {calculator.formatar_moeda(val_item)}"
        )
        botoes.append(
            [
                InlineKeyboardButton(f"✏️ Editar #{idx + 1}", callback_data=f"editar_item_{idx}"),
                InlineKeyboardButton(f"❌ Remover #{idx + 1}", callback_data=f"remover_item_{idx}"),
            ]
        )

    linhas.append("\n" + _montar_resumo_parcial(itens))

    botoes.append(
        [
            InlineKeyboardButton("🧹 Limpar Todos", callback_data="limpar_itens"),
            InlineKeyboardButton("⬅️ Continuar Adicionando", callback_data="voltar_itens"),
        ]
    )
    botoes.append([InlineKeyboardButton("✅ Gerar PDF do Orçamento", callback_data="finalizar_pdf")])
    return "\n".join(linhas), InlineKeyboardMarkup(botoes)


def _teclado_escolher_campo_edicao() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("🔢 Quantidade", callback_data="editar_campo_qtde"),
                InlineKeyboardButton("💰 Valor Unitário", callback_data="editar_campo_valor"),
            ],
            [
                InlineKeyboardButton("📝 Descrição", callback_data="editar_campo_desc"),
                InlineKeyboardButton("🏷️ Código do Produto", callback_data="editar_campo_codigo"),
            ],
            [InlineKeyboardButton("⬅️ Voltar aos Itens", callback_data="gerenciar_itens")],
        ]
    )


def _teclado_menu_principal() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("🧾 Novo Orçamento", callback_data="menu_novo")],
            [
                InlineKeyboardButton("📋 Catálogo", callback_data="menu_catalogo"),
                InlineKeyboardButton("🗂️ Histórico", callback_data="menu_historico"),
            ],
            [
                InlineKeyboardButton("🏢 Dados da Empresa", callback_data="menu_empresa"),
                InlineKeyboardButton("📡 Status das APIs", callback_data="menu_status"),
            ],
            [
                InlineKeyboardButton("⚙️ Configurações", callback_data="menu_config"),
                InlineKeyboardButton("📖 Tutorial", callback_data="tut_menu"),
            ],
        ]
    )


def _montar_view_configuracoes(user_id: int) -> tuple[str, InlineKeyboardMarkup]:
    qtd_orc = database.contar_orcamentos(user_id=user_id)
    empresa = database.obter_empresa(user_id=user_id)
    emp_nome = empresa.get("empresa_nome", "").strip()
    emp_status = html.escape(emp_nome) if emp_nome else "<i>(vazio)</i>"
    qtd_cat = len(_obter_catalogo(user_id))

    texto = (
        "⚙️ <b>Configurações da Sua Conta</b>\n\n"
        "📊 <b>Dados salvos apenas na sua conta agora:</b>\n"
        f"• <b>Histórico (e dados de clientes):</b> {qtd_orc} orçamento(s)\n"
        f"• <b>Empresa emissora:</b> {emp_status}\n"
        f"• <b>Seu catálogo de produtos:</b> {qtd_cat} produto(s)\n"
        "• <b>Armazenamento de PDFs:</b> ☁️ Nuvem do Telegram (0 arquivos no disco)\n\n"
        "<i>Seus dados são 100% isolados da conta de outros usuários.</i>\n\n"
        "Escolha o que deseja limpar:"
    )
    teclado = InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("🗑️ Limpar Meu Histórico (inclui clientes)", callback_data="cfg_pedir_historico")],
            [InlineKeyboardButton("🏢 Limpar Minha Empresa", callback_data="cfg_pedir_empresa")],
            [InlineKeyboardButton("📋 Limpar Meu Catálogo", callback_data="cfg_pedir_catalogo")],
            [InlineKeyboardButton("⚠️ Apagar Tudo da Minha Conta", callback_data="cfg_pedir_tudo")],
            [InlineKeyboardButton("🏠 Menu Principal", callback_data="menu_principal")],
        ]
    )
    return texto, teclado


def _teclado_voltar_menu() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("🧾 Novo Orçamento", callback_data="menu_novo"),
                InlineKeyboardButton("🏠 Menu Principal", callback_data="menu_principal"),
            ]
        ]
    )


def _teclado_catalogo_acoes(tem_produtos: bool) -> InlineKeyboardMarkup:
    primeira_linha = [InlineKeyboardButton("➕ Novo Produto", callback_data="cat_novo")]
    if tem_produtos:
        primeira_linha.append(InlineKeyboardButton("⚙️ Editar / Excluir", callback_data="cat_gerenciar"))
    return InlineKeyboardMarkup(
        [
            primeira_linha,
            [
                InlineKeyboardButton("🧾 Novo Orçamento", callback_data="menu_novo"),
                InlineKeyboardButton("🏠 Menu Principal", callback_data="menu_principal"),
            ],
        ]
    )


def _montar_view_gerenciar_catalogo(
    catalogo: list[dict[str, Any]],
    em_orcamento: bool = False,
) -> tuple[str, InlineKeyboardMarkup]:
    prefix = "novo_cat" if em_orcamento else "cat"
    voltar_cb = "voltar_itens" if em_orcamento else "menu_catalogo"
    voltar_label = "⬅️ Voltar ao Orçamento" if em_orcamento else "⬅️ Voltar ao Catálogo"

    if not catalogo:
        botoes_vazio = [[InlineKeyboardButton("➕ Novo Produto", callback_data=f"{prefix}_novo")]]
        if em_orcamento:
            botoes_vazio.append([InlineKeyboardButton(voltar_label, callback_data="voltar_itens")])
        else:
            botoes_vazio.append([InlineKeyboardButton("🏠 Menu Principal", callback_data="menu_principal")])
        return (
            "📭 <b>O catálogo está vazio.</b>\n\n"
            "Clique em <b>➕ Novo Produto</b> para cadastrar o primeiro item em <code>catalogo.json</code>.",
            InlineKeyboardMarkup(botoes_vazio),
        )

    linhas = ["⚙️ <b>Gerenciar Catálogo (<code>catalogo.json</code>)</b>\n", "Escolha editar ou excluir um produto:\n"]
    botoes: list[list[InlineKeyboardButton]] = []

    for item in catalogo:
        cod = str(item["codigo"]).zfill(2)
        desc = html.escape(str(item["descricao"]))
        un = html.escape(str(item.get("un", "UN")))
        preco = calculator.formatar_moeda(float(item["valor_unitario"]))
        linhas.append(f"• <code>{cod}</code> — {desc} (R$ {preco}/{un})")
        botoes.append(
            [
                InlineKeyboardButton(f"✏️ Editar {cod}", callback_data=f"{prefix}_edit_{cod}"),
                InlineKeyboardButton(f"🗑️ Excluir {cod}", callback_data=f"{prefix}_del_{cod}"),
            ]
        )

    botoes.append(
        [
            InlineKeyboardButton("➕ Novo Produto", callback_data=f"{prefix}_novo"),
            InlineKeyboardButton(voltar_label, callback_data=voltar_cb),
        ]
    )
    if not em_orcamento:
        botoes.append([InlineKeyboardButton("🏠 Menu Principal", callback_data="menu_principal")])
    return "\n".join(linhas), InlineKeyboardMarkup(botoes)


def _teclado_cat_campos(codigo: str, em_orcamento: bool = False) -> InlineKeyboardMarkup:
    prefix = "novo_cat" if em_orcamento else "cat"
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("🔢 Nº no Catálogo", callback_data=f"{prefix}_campo_codigo_{codigo}"),
                InlineKeyboardButton("🏷️ Código/EAN (PDF)", callback_data=f"{prefix}_campo_ean_{codigo}"),
            ],
            [
                InlineKeyboardButton("📝 Descrição", callback_data=f"{prefix}_campo_descricao_{codigo}"),
                InlineKeyboardButton("💰 Preço", callback_data=f"{prefix}_campo_valor_unitario_{codigo}"),
            ],
            [InlineKeyboardButton("📦 Unidade (UN/CX/PC)", callback_data=f"{prefix}_campo_un_{codigo}")],
            [InlineKeyboardButton("⬅️ Voltar ao Catálogo", callback_data=f"{prefix}_gerenciar")],
        ]
    )


def _teclado_tutorial_menu() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("1️⃣ Cliente automático (CNPJ / CEP)", callback_data="tut_cliente")],
            [InlineKeyboardButton("2️⃣ Itens do catálogo, avulsos e descontos", callback_data="tut_itens")],
            [InlineKeyboardButton("3️⃣ Como funcionam as APIs e /status", callback_data="tut_apis")],
            [InlineKeyboardButton("4️⃣ Histórico e reenvio de PDFs", callback_data="tut_historico")],
            [InlineKeyboardButton("🏠 Voltar ao Menu Principal", callback_data="menu_principal")],
        ]
    )


def _teclado_tutorial_voltar() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("⬅️ Voltar ao Tutorial", callback_data="tut_menu")],
            [InlineKeyboardButton("🏠 Menu Principal", callback_data="menu_principal")],
        ]
    )


TUTORIAL_TEXTOS = {
    "tut_menu": (
        "📖 <b>Tutorial Rápido do OrçaBot</b>\n\n"
        "Você gera um orçamento em PDF em <b>3 passos simples</b>:\n"
        "1️⃣ Envie /novo e digite o <b>CNPJ</b> ou <b>CEP</b> do cliente (ou clique em <i>Pular</i>).\n"
        "2️⃣ Envie os itens usando o catálogo (ex.: <code>01 2</code>) ou avulso.\n"
        "3️⃣ Clique em <b>✅ Gerar PDF do Orçamento</b> e receba o arquivo pronto!\n\n"
        "<i>Escolha um tópico abaixo para ver exemplos detalhados:</i>"
    ),
    "tut_cliente": (
        "1️⃣ <b>Preenchimento Automático do Cliente</b>\n\n"
        "Ao iniciar /novo, você pode informar:\n"
        "• <b>CNPJ (14 dígitos)</b> — ex.: <code>00000000000191</code>\n"
        "  Puxa sozinho: Razão Social, Endereço, Bairro, CEP, Cidade/UF e Telefone.\n"
        "• <b>CEP (8 dígitos)</b> — ex.: <code>96015000</code>\n"
        "  Puxa sozinho: Rua, Bairro e Cidade/UF, e depois pede só o nome do cliente.\n"
        "• <b>Manual:</b> clique em <i>⏭️ Pular</i> se não quiser consultar nenhuma API."
    ),
    "tut_itens": (
        "2️⃣ <b>Como Adicionar Itens e Regras de Desconto</b>\n\n"
        "<b>Modo Catálogo</b> (veja os códigos em /catalogo):\n"
        "• <code>01</code> → adiciona 1 unidade do item 01\n"
        "• <code>01 3</code> ou <code>01 x 3</code> → adiciona 3 unidades do item 01\n\n"
        "<b>Modo Item Avulso</b> (separado por ponto e vírgula):\n"
        "• <code>Descrição; qtde; valor</code>\n"
        "  Ex.: <code>Cabo Patch 5m; 4; 25,00</code>\n"
        "• Com unidade personalizada:\n"
        "  Ex.: <code>Serviço de Rede; 2; HR; 120,00</code>\n\n"
        "<b>✏️ Editar ou remover item adicionado:</b>\n"
        "• Clique em <b>✏️ Editar / Remover</b> para alterar quantidade, valor, descrição ou excluir qualquer item.\n"
        "• Por texto: <code>remover</code> (apaga o último) ou <code>remover 2</code> (apaga o item #2).\n\n"
        "<b>🏷️ Desconto Automático (Atacado):</b>\n"
        f"• A partir de R$ {calculator.formatar_moeda(config.DESCONTO_ATACADO_MIN)} → <b>{config.DESCONTO_ATACADO_PCT:.0f}% OFF</b>"
    ),
    "tut_apis": (
        "3️⃣ <b>APIs Integradas e Resiliência de Rede</b>\n\n"
        "• <b>Telegram Bot API:</b> recebe comandos e entrega o PDF gerado.\n"
        "• <b>ViaCEP (primária de CEP):</b> busca endereço completo pelo CEP.\n"
        "• <b>BrasilAPI:</b> consulta CNPJ (primária) e atua como <b>fallback de CEP</b> se o ViaCEP falhar.\n"
        "• <b>ReceitaWS:</b> atua como <b>fallback de CNPJ</b> se a BrasilAPI der timeout ou erro.\n"
        + (
            "• <b>Discord Webhook:</b> envia log de auditoria automático a cada orçamento.\n"
            if config.DISCORD_WEBHOOK_URL
            else ""
        )
        + "\n💡 Use /status a qualquer momento para medir o HTTP status e a latência (ms) das APIs!"
    ),
    "tut_historico": (
        "4️⃣ <b>Histórico e Reenvio de PDFs</b>\n\n"
        "Todo orçamento emitido ganha um <b>número sequencial</b> e é salvo no banco SQLite.\n\n"
        "• /historico → mostra os 5 últimos orçamentos com cliente, valor e data.\n"
        "• /pdf <code>1</code> → reenvia o PDF do orçamento nº 1 (se o arquivo foi apagado do disco, "
        "o bot regera automaticamente usando o JSON salvo no banco!)."
    ),
}


# ==============================================================================
# Comandos Gerais
# ==============================================================================


def _texto_menu_principal(update: Update) -> str:
    user = update.effective_user
    nome = html.escape(user.first_name) if user and user.first_name else "usuário"

    return (
        f"👋 Olá, <b>{nome}</b>! Bem-vindo ao <b>OrçaBot</b>.\n\n"
        "Eu automatizo a criação de <b>orçamentos em PDF</b> integrando consultas de "
        "<b>CNPJ/CEP</b>, cálculo automático de descontos e histórico salvo <b>exclusivamente na sua conta</b>.\n\n"
        "📌 <b>Comandos disponíveis:</b>\n"
        "• /novo — Criar um novo orçamento em PDF\n"
        "• /empresa — Configurar dados da sua empresa no PDF\n"
        "• /catalogo — Ver e editar seu catálogo de produtos\n"
        "• /historico — Listar seus últimos orçamentos gerados\n"
        "• /pdf <code>&lt;numero&gt;</code> — Reenviar um PDF salvo (ex.: <code>/pdf 1</code>)\n"
        "• /config — Configurações e limpeza dos seus dados\n"
        "• /status — Testar conectividade e latência das APIs\n"
        "• /tutorial — Guia passo a passo interativo\n"
        "• /cancelar — Cancelar operação em andamento\n\n"
        "👇 <b>Ou use o menu interativo abaixo:</b>"
    )


def _montar_historico_view(user_id: int) -> tuple[str, InlineKeyboardMarkup]:
    registros = database.listar_ultimos(user_id=user_id, limit=5)
    if not registros:
        return (
            "📭 <b>Nenhum orçamento registrado na sua conta ainda.</b>\n\n"
            "Clique em <b>🧾 Novo Orçamento</b> para emitir o primeiro!",
            _teclado_voltar_menu(),
        )

    linhas = ["🗂️ <b>Seus Últimos 5 Orçamentos Emitidos</b>\n"]
    botoes: list[list[InlineKeyboardButton]] = []
    for reg in registros:
        num = html.escape(reg["numero"])
        cliente = html.escape(reg["cliente_nome"])
        emissao = html.escape(reg["emissao"])
        total = calculator.formatar_moeda(float(reg["valor_total"]))
        desc_info = f" ({reg['desconto_pct']:.0f}% desc.)" if reg["desconto_pct"] > 0 else ""
        linhas.append(
            f"• <b>#{num}</b> — {cliente}\n"
            f"   💰 R$ {total}{desc_info} | 🕒 {emissao}"
        )
        botoes.append(
            [InlineKeyboardButton(f"📄 Baixar PDF #{num}", callback_data=f"menu_pdf_{reg['numero']}")]
        )

    botoes.append([InlineKeyboardButton("🏠 Menu Principal", callback_data="menu_principal")])
    return "\n".join(linhas), InlineKeyboardMarkup(botoes)


async def _montar_status_texto(user_id: int) -> str:
    resultados_apis = await asyncio.to_thread(api_client.verificar_saude_apis)

    linhas = ["📡 <b>Diagnóstico de Rede e Serviços</b>\n"]
    for res in resultados_apis:
        icone = "🟢" if res["ok"] else "🔴"
        detalhe = (
            f"HTTP {res['status_code']} • {res['latencia_ms']} ms"
            if res["status_code"] is not None
            else f"Erro: {html.escape(str(res.get('erro', 'Falha')))} • {res['latencia_ms']} ms"
        )
        linhas.append(f"{icone} <b>{html.escape(res['servico'])}:</b> {detalhe}")

    if config.DISCORD_WEBHOOK_URL:
        linhas.append("💬 <b>Discord Webhook:</b> 🟢 Configurado")
    qtd_historico = database.contar_orcamentos(user_id=user_id)
    linhas.append(f"🗄️ <b>Banco SQLite (sua conta):</b> 🟢 Operacional ({qtd_historico} registro(s))")
    linhas.append("☁️ <b>Armazenamento de PDFs:</b> Telegram Cloud (em memória / sem disco)")
    linhas.append(f"⏱️ <b>Timeout HTTP configurado:</b> {config.API_TIMEOUT_SECONDS:g}s")
    return "\n".join(linhas)


async def _enviar_pdf_salvo(destino, numero: str, user_id: int) -> None:
    registro = database.buscar_por_numero(numero, user_id=user_id)
    if not registro:
        await destino.reply_html("❌ Orçamento não encontrado no seu histórico.", reply_markup=_teclado_voltar_menu())
        return

    caption = f"📄 Reenvio do Orçamento #{registro['numero']} — {registro['cliente_nome']}"
    file_id = str(registro.get("telegram_file_id", "")).strip()

    if file_id:
        try:
            await destino.reply_document(
                document=file_id,
                caption=caption,
                reply_markup=_teclado_voltar_menu(),
            )
            return
        except Exception as exc:
            logger.warning("Falha ao reenviar via file_id (%s); regerando em memória...", exc)

    # Fallback: regera o PDF 100% em memória RAM a partir do JSON salvo no SQLite
    pdf_bytes = pdf_engine.generate_pdf_bytes(registro["payload"])
    arquivo_memoria = io.BytesIO(pdf_bytes)
    arquivo_memoria.name = f"Orcamento_{registro['numero']}.pdf"
    await destino.reply_document(
        document=arquivo_memoria,
        filename=arquivo_memoria.name,
        caption=caption,
        reply_markup=_teclado_voltar_menu(),
    )


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not _usuario_autorizado(update):
        await _negar_acesso(update)
        return ConversationHandler.END

    context.user_data.clear()
    await update.message.reply_html(
        _texto_menu_principal(update),
        reply_markup=_teclado_menu_principal(),
    )
    return ConversationHandler.END


async def cmd_tutorial(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _usuario_autorizado(update):
        await _negar_acesso(update)
        return

    await update.message.reply_html(
        TUTORIAL_TEXTOS["tut_menu"],
        reply_markup=_teclado_tutorial_menu(),
    )


async def _responder_callback(query, texto: str, reply_markup: InlineKeyboardMarkup | None = None) -> None:
    """Edita a mensagem se for texto, ou envia uma nova se o botão estiver num PDF/mídia."""
    if query.message and query.message.text:
        await query.edit_message_text(texto, parse_mode="HTML", reply_markup=reply_markup)
    elif query.message:
        await query.message.reply_html(texto, reply_markup=reply_markup)


async def callback_menu(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _usuario_autorizado(update):
        await _negar_acesso(update)
        return

    query = update.callback_query
    await query.answer()
    chave = query.data or ""
    user_id = _uid(update)

    if chave == "menu_principal":
        await _responder_callback(
            query,
            _texto_menu_principal(update),
            reply_markup=_teclado_menu_principal(),
        )
        return

    if chave == "menu_config":
        texto, teclado = _montar_view_configuracoes(user_id)
        await _responder_callback(query, texto, reply_markup=teclado)
        return

    if chave.startswith("cfg_pedir_"):
        alvo = chave.replace("cfg_pedir_", "", 1)
        descricoes = {
            "historico": "todo o <b>seu histórico de orçamentos</b> (incluindo dados de clientes salvos neles), reiniciando sua numeração para #000000001",
            "empresa": "todos os <b>dados da sua empresa emissora</b> salvos na sua conta",
            "catalogo": "todos os <b>produtos do seu catálogo</b>",
            "tudo": "<b>TUDO da sua conta</b>: seu histórico, dados de clientes, sua empresa e seu catálogo",
        }
        desc = descricoes.get(alvo)
        if not desc:
            return
        teclado_conf = InlineKeyboardMarkup(
            [
                [InlineKeyboardButton("✅ Sim, confirmar exclusão", callback_data=f"cfg_confirmar_{alvo}")],
                [InlineKeyboardButton("❌ Cancelar", callback_data="menu_config")],
            ]
        )
        await _responder_callback(
            query,
            f"⚠️ <b>Confirmação de Exclusão</b>\n\n"
            f"Tem certeza que deseja apagar {desc}?\n\n"
            "<i>Esta ação afeta apenas a sua conta e não pode ser desfeita.</i>",
            reply_markup=teclado_conf,
        )
        return

    if chave.startswith("cfg_confirmar_"):
        alvo = chave.replace("cfg_confirmar_", "", 1)
        resumo_acao = ""
        if alvo == "historico":
            qtd_reg = database.limpar_historico(user_id=user_id)
            resumo_acao = f"✅ Seu histórico foi limpo ({qtd_reg} orçamento(s) removido(s))."
            logger.info("Limpeza user=%s: histórico zerado (%s registros).", user_id, qtd_reg)
        elif alvo == "empresa":
            database.limpar_empresa(user_id=user_id)
            resumo_acao = "✅ Dados da sua empresa emissora excluídos."
            logger.info("Limpeza user=%s: dados da empresa zerados.", user_id)
        elif alvo == "catalogo":
            database.salvar_catalogo_usuario(user_id, [])
            resumo_acao = "✅ Seu catálogo foi esvaziado."
            logger.info("Limpeza user=%s: catálogo esvaziado.", user_id)
        elif alvo == "tudo":
            qtd_reg = database.limpar_historico(user_id=user_id)
            database.limpar_empresa(user_id=user_id)
            database.salvar_catalogo_usuario(user_id, [])
            resumo_acao = (
                f"✅ Reset completo da sua conta realizado!\n"
                f"• {qtd_reg} orçamento(s) removido(s)\n"
                "• Dados da empresa limpos\n"
                "• Catálogo esvaziado"
            )
            logger.info("Limpeza user=%s: RESET COMPLETO executado.", user_id)

        texto_cfg, teclado_cfg = _montar_view_configuracoes(user_id)
        await _responder_callback(
            query,
            f"{resumo_acao}\n\n{texto_cfg}",
            reply_markup=teclado_cfg,
        )
        return

    if chave == "menu_empresa":
        empresa = database.obter_empresa(user_id=user_id)
        texto, teclado = _montar_view_empresa(empresa, modo_edicao=False)
        await _responder_callback(query, texto, reply_markup=teclado)
        return

    if chave == "menu_catalogo":
        catalogo = _obter_catalogo(user_id)
        await _responder_callback(
            query,
            _formatar_texto_catalogo(catalogo),
            reply_markup=_teclado_catalogo_acoes(bool(catalogo)),
        )
        return

    if chave == "menu_historico":
        texto, teclado = _montar_historico_view(user_id)
        await _responder_callback(query, texto, reply_markup=teclado)
        return

    if chave == "menu_status":
        if query.message and query.message.text:
            await query.edit_message_text("🔎 Testando conectividade e latência das integrações...", parse_mode="HTML")
            texto_status = await _montar_status_texto(user_id)
            await query.edit_message_text(
                texto_status,
                parse_mode="HTML",
                reply_markup=_teclado_voltar_menu(),
            )
        else:
            aguarde = await query.message.reply_html("🔎 Testando conectividade e latência das integrações...")
            texto_status = await _montar_status_texto(user_id)
            await aguarde.edit_text(texto_status, parse_mode="HTML", reply_markup=_teclado_voltar_menu())
        return

    if chave.startswith("menu_pdf_"):
        numero = chave.replace("menu_pdf_", "", 1)
        await _enviar_pdf_salvo(query.message, numero, user_id=user_id)
        return

    texto = TUTORIAL_TEXTOS.get(chave, TUTORIAL_TEXTOS["tut_menu"])
    teclado = _teclado_tutorial_menu() if chave == "tut_menu" else _teclado_tutorial_voltar()
    await _responder_callback(query, texto, reply_markup=teclado)


async def cmd_config(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _usuario_autorizado(update):
        await _negar_acesso(update)
        return

    texto, teclado = _montar_view_configuracoes(_uid(update))
    await update.message.reply_html(texto, reply_markup=teclado)


async def cmd_empresa(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _usuario_autorizado(update):
        await _negar_acesso(update)
        return

    empresa = database.obter_empresa(user_id=_uid(update))
    texto, teclado = _montar_view_empresa(empresa, modo_edicao=False)
    await update.message.reply_html(texto, reply_markup=teclado)


async def callback_emp_editar_menu(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not _usuario_autorizado(update):
        await _negar_acesso(update)
        return ConversationHandler.END

    query = update.callback_query
    await query.answer()
    empresa = database.obter_empresa(user_id=_uid(update))
    texto, teclado = _montar_view_empresa(empresa, modo_edicao=True)
    await _responder_callback(query, texto, reply_markup=teclado)
    return ConversationHandler.END


async def callback_emp_limpar(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _usuario_autorizado(update):
        await _negar_acesso(update)
        return

    query = update.callback_query
    user_id = _uid(update)
    database.limpar_empresa(user_id=user_id)
    empresa = database.obter_empresa(user_id=user_id)
    await query.answer("Dados da sua empresa limpos!")
    texto, teclado = _montar_view_empresa(empresa, modo_edicao=False)
    await _responder_callback(query, texto, reply_markup=teclado)


async def callback_emp_cnpj_api(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not _usuario_autorizado(update):
        await _negar_acesso(update)
        return ConversationHandler.END

    query = update.callback_query
    await query.answer()
    teclado = InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Voltar", callback_data="emp_editar_menu")]])
    await _responder_callback(
        query,
        "🌐 <b>Preencher Dados da Empresa via CNPJ</b>\n\n"
        "Digite o <b>CNPJ (14 dígitos)</b> da empresa emissora para preencher automaticamente "
        "via BrasilAPI / ReceitaWS:",
        reply_markup=teclado,
    )
    return ESTADO_EMP_CNPJ


async def receber_emp_cnpj(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    texto = (update.message.text or "").strip()
    teclado = InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Voltar", callback_data="emp_editar_menu")]])
    status_msg = await update.message.reply_html("🌐 Consultando CNPJ da empresa...")
    resultado = await asyncio.to_thread(api_client.consultar_cnpj, texto)

    if not resultado["ok"]:
        await status_msg.edit_text(
            f"⚠️ {html.escape(resultado['erro'])}\n\nDigite um CNPJ válido ou clique em Voltar:",
            parse_mode="HTML",
            reply_markup=teclado,
        )
        return ESTADO_EMP_CNPJ

    d = resultado["dados"]
    empresa_atualizada = database.salvar_empresa(
        {
            "empresa_nome": d["cliente_nome"],
            "empresa_cnpj": d["cliente_cpf"],
            "empresa_end": d["cliente_end"],
            "empresa_bairro": d["cliente_bairro"],
            "empresa_cidade": d["cliente_cidade"],
            "empresa_cep": d["cliente_cep"],
            "empresa_fone": d["cliente_fone"],
        },
        user_id=_uid(update),
    )
    texto_emp, teclado_emp = _montar_view_empresa(empresa_atualizada, modo_edicao=False)
    await status_msg.edit_text(
        f"✅ <b>Empresa atualizada via {html.escape(resultado['origem_api'])}!</b>\n\n{texto_emp}",
        parse_mode="HTML",
        reply_markup=teclado_emp,
    )
    return ConversationHandler.END


async def callback_emp_campo(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not _usuario_autorizado(update):
        await _negar_acesso(update)
        return ConversationHandler.END

    query = update.callback_query
    await query.answer()
    campo = (query.data or "").replace("emp_campo_", "", 1)
    context.user_data["emp_edit_campo"] = campo
    rotulo = CAMPOS_EMPRESA.get(campo, campo)
    atual = database.obter_empresa(user_id=_uid(update)).get(campo, "")

    teclado = InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Cancelar", callback_data="emp_editar_menu")]])
    await _responder_callback(
        query,
        f"✏️ Digite o novo valor para <b>{rotulo}</b>:\n"
        f"Atual: <code>{html.escape(atual) if atual else '(em branco)'}</code>\n\n"
        "<i>Envie <code>-</code> para deixar em branco (não aparecerá no PDF).</i>",
        reply_markup=teclado,
    )
    return ESTADO_EMP_CAMPO


async def receber_emp_campo(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    campo = context.user_data.pop("emp_edit_campo", None)
    if not campo or campo not in CAMPOS_EMPRESA:
        await update.message.reply_html("⚠️ Sessão expirada.", reply_markup=_teclado_voltar_menu())
        return ConversationHandler.END

    valor = (update.message.text or "").strip()
    if valor == "-":
        valor = ""

    empresa = database.salvar_empresa({campo: valor}, user_id=_uid(update))
    texto_emp, teclado_emp = _montar_view_empresa(empresa, modo_edicao=True)
    await update.message.reply_html(
        f"✅ <b>{CAMPOS_EMPRESA[campo]}</b> atualizado!\n\n{texto_emp}",
        reply_markup=teclado_emp,
    )
    return ConversationHandler.END


async def cmd_catalogo(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _usuario_autorizado(update):
        await _negar_acesso(update)
        return

    catalogo = _obter_catalogo(_uid(update))
    await update.message.reply_html(
        _formatar_texto_catalogo(catalogo),
        reply_markup=_teclado_catalogo_acoes(bool(catalogo)),
    )


# ==============================================================================
# Gerenciamento do Catálogo (isolado por conta do Telegram)
# ==============================================================================


async def callback_cat_gerenciar(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not _usuario_autorizado(update):
        await _negar_acesso(update)
        return ConversationHandler.END

    query = update.callback_query
    await query.answer()
    context.user_data.pop("cat_edit_codigo", None)
    context.user_data.pop("cat_edit_campo", None)

    catalogo = _obter_catalogo(_uid(update))
    texto, teclado = _montar_view_gerenciar_catalogo(catalogo)
    await _responder_callback(query, texto, reply_markup=teclado)
    return ConversationHandler.END


async def callback_cat_excluir(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _usuario_autorizado(update):
        await _negar_acesso(update)
        return

    query = update.callback_query
    user_id = _uid(update)
    codigo = (query.data or "").replace("cat_del_", "", 1)
    removido = _excluir_produto(user_id, codigo)

    if removido:
        await query.answer(f"Produto {codigo} excluído!")
        logger.info("User=%s excluiu produto #%s (%s).", user_id, codigo, removido["descricao"])
    else:
        await query.answer("Produto já foi removido.")

    catalogo = _obter_catalogo(user_id)
    texto, teclado = _montar_view_gerenciar_catalogo(catalogo)
    await _responder_callback(query, texto, reply_markup=teclado)


async def callback_cat_novo(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not _usuario_autorizado(update):
        await _negar_acesso(update)
        return ConversationHandler.END

    query = update.callback_query
    await query.answer()
    teclado_cancel = InlineKeyboardMarkup(
        [[InlineKeyboardButton("⬅️ Cancelar e Voltar", callback_data="cat_gerenciar")]]
    )
    await _responder_callback(
        query,
        "➕ <b>Cadastrar Novo Produto no Catálogo</b>\n\n"
        "Envie o produto separado por ponto e vírgula (<code>;</code>):\n"
        "• <code>Descrição; Preço</code> (unidade padrão: UN)\n"
        "• <code>Descrição; Unidade; Preço</code>\n\n"
        "<i>Exemplos:</i>\n"
        "<code>Fonte 12V 2A; 39,90</code>\n"
        "<code>Cabo Coaxial 100m; RL; 189,00</code>",
        reply_markup=teclado_cancel,
    )
    return ESTADO_CAT_NOVO


async def receber_cat_novo(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    texto = (update.message.text or "").strip()
    teclado_cancel = InlineKeyboardMarkup(
        [[InlineKeyboardButton("⬅️ Cancelar e Voltar", callback_data="cat_gerenciar")]]
    )

    partes = [p.strip() for p in texto.split(";")]
    if len(partes) == 2:
        descricao, preco_raw = partes
        unidade = "UN"
    elif len(partes) == 3:
        descricao, unidade, preco_raw = partes
        if unidade.isdigit():
            await update.message.reply_html(
                "⚠️ O segundo campo é a <b>Unidade</b> (ex.: <code>UN</code>, <code>KG</code>, <code>MT</code>, <code>CX</code>), "
                "e não a quantidade!\n"
                "Se quiser usar unidade padrão <code>UN</code>, envie apenas:\n"
                "<code>Descrição; Preço</code> (ex.: <code>Fio de Cobre 1kg; 121,90</code>)",
                reply_markup=teclado_cancel,
            )
            return ESTADO_CAT_NOVO
    else:
        await update.message.reply_html(
            "⚠️ Formato inválido. Use:\n"
            "<code>Descrição; Preço</code> ou <code>Descrição; UN; Preço</code>\n"
            "Ex.: <code>Fonte 12V 2A; UN; 39,90</code>",
            reply_markup=teclado_cancel,
        )
        return ESTADO_CAT_NOVO

    if not descricao:
        await update.message.reply_html("⚠️ A descrição não pode ficar vazia.", reply_markup=teclado_cancel)
        return ESTADO_CAT_NOVO

    try:
        preco = calculator._parse_numero(preco_raw)
        if preco < 0:
            raise ValueError("preço negativo")
    except ValueError:
        await update.message.reply_html(
            "⚠️ Preço inválido. Digite um valor como <code>39,90</code>.",
            reply_markup=teclado_cancel,
        )
        return ESTADO_CAT_NOVO

    user_id = _uid(update)
    novo = _adicionar_produto(user_id, descricao=descricao, valor_unitario=preco, un=unidade)
    logger.info("User=%s cadastrou produto #%s (%s).", user_id, novo["codigo"], novo["descricao"])

    catalogo = _obter_catalogo(user_id)
    await update.message.reply_html(
        f"✅ <b>Produto cadastrado no seu catálogo!</b>\n\n"
        f"• <b>Código:</b> <code>{novo['codigo']}</code>\n"
        f"• <b>Descrição:</b> {html.escape(novo['descricao'])}\n"
        f"• <b>Preço:</b> R$ {calculator.formatar_moeda(novo['valor_unitario'])} / {html.escape(novo['un'])}",
        reply_markup=_teclado_catalogo_acoes(bool(catalogo)),
    )
    return ConversationHandler.END


async def callback_cat_editar_escolher(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _usuario_autorizado(update):
        await _negar_acesso(update)
        return

    query = update.callback_query
    await query.answer()
    codigo = (query.data or "").replace("cat_edit_", "", 1)

    catalogo = _obter_catalogo(_uid(update))
    produto = next((p for p in catalogo if str(p.get("codigo", "")).zfill(2) == codigo), None)
    if not produto:
        texto, teclado = _montar_view_gerenciar_catalogo(catalogo)
        await _responder_callback(query, texto, reply_markup=teclado)
        return

    await _responder_callback(
        query,
        f"✏️ <b>Editando Produto <code>{codigo}</code> do Catálogo</b>\n\n"
        f"• <b>Nº no Catálogo:</b> <code>{codigo}</code>\n"
        f"• <b>Código/EAN (PDF):</b> <code>{html.escape(str(produto.get('ean', '')))}</code>\n"
        f"• <b>Descrição:</b> {html.escape(str(produto['descricao']))}\n"
        f"• <b>Preço:</b> R$ {calculator.formatar_moeda(float(produto['valor_unitario']))}\n"
        f"• <b>Unidade:</b> {html.escape(str(produto.get('un', 'UN')))}\n\n"
        "Qual campo você deseja alterar?",
        reply_markup=_teclado_cat_campos(codigo),
    )


async def callback_cat_editar_campo(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not _usuario_autorizado(update):
        await _negar_acesso(update)
        return ConversationHandler.END

    query = update.callback_query
    await query.answer()
    # Formato: cat_campo_<campo>_<codigo>
    resto = (query.data or "").replace("cat_campo_", "", 1)
    campo, codigo = resto.rsplit("_", 1)

    context.user_data["cat_edit_codigo"] = codigo
    context.user_data["cat_edit_campo"] = campo

    teclado_cancel = InlineKeyboardMarkup(
        [[InlineKeyboardButton("⬅️ Cancelar Edição", callback_data="cat_gerenciar")]]
    )
    prompts = {
        "codigo": f"🔢 Digite o <b>novo número no catálogo</b> para o produto <code>{codigo}</code> (1 a 3 dígitos, ex.: <code>10</code>):",
        "ean": f"🏷️ Digite o <b>novo Código/EAN (PDF)</b> para o produto <code>{codigo}</code> (ex.: <code>7890001000099</code>):",
        "descricao": f"📝 Digite a <b>nova descrição</b> para o produto <code>{codigo}</code>:",
        "valor_unitario": f"💰 Digite o <b>novo preço</b> para o produto <code>{codigo}</code> (ex.: <code>149,90</code>):",
        "un": f"📦 Digite a <b>nova unidade</b> para o produto <code>{codigo}</code> (ex.: <code>UN</code>, <code>CX</code>, <code>MT</code>):",
    }
    await _responder_callback(query, prompts.get(campo, prompts["descricao"]), reply_markup=teclado_cancel)
    return ESTADO_CAT_EDITAR_VALOR


async def receber_cat_editar_valor(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    texto = (update.message.text or "").strip()
    codigo = context.user_data.get("cat_edit_codigo")
    campo = context.user_data.get("cat_edit_campo")
    teclado_cancel = InlineKeyboardMarkup(
        [[InlineKeyboardButton("⬅️ Cancelar Edição", callback_data="cat_gerenciar")]]
    )

    if not codigo or not campo:
        await update.message.reply_html("⚠️ Sessão expirada.", reply_markup=_teclado_voltar_menu())
        return ConversationHandler.END

    valor_validado: Any = texto
    if campo == "valor_unitario":
        try:
            valor_validado = calculator._parse_numero(texto)
            if valor_validado < 0:
                raise ValueError("negativo")
        except ValueError:
            await update.message.reply_html(
                "⚠️ Preço inválido. Digite um valor como <code>149,90</code>.",
                reply_markup=teclado_cancel,
            )
            return ESTADO_CAT_EDITAR_VALOR
    elif not texto:
        await update.message.reply_html("⚠️ O valor não pode ficar vazio.", reply_markup=teclado_cancel)
        return ESTADO_CAT_EDITAR_VALOR

    user_id = _uid(update)
    try:
        atualizado = _editar_produto(user_id, codigo=codigo, campo=campo, novo_valor=valor_validado)
    except ValueError as exc:
        await update.message.reply_html(f"⚠️ {html.escape(str(exc))}", reply_markup=teclado_cancel)
        return ESTADO_CAT_EDITAR_VALOR

    context.user_data.pop("cat_edit_codigo", None)
    context.user_data.pop("cat_edit_campo", None)

    if not atualizado:
        await update.message.reply_html("❌ Produto não encontrado.", reply_markup=_teclado_voltar_menu())
        return ConversationHandler.END

    logger.info("User=%s atualizou produto #%s (%s).", user_id, atualizado["codigo"], campo)
    catalogo = _obter_catalogo(user_id)
    await update.message.reply_html(
        f"✅ <b>Produto <code>{atualizado['codigo']}</code> atualizado no seu catálogo!</b>\n\n"
        f"• <b>Nº no Catálogo:</b> <code>{atualizado['codigo']}</code>\n"
        f"• <b>Código/EAN (PDF):</b> <code>{html.escape(str(atualizado.get('ean', '')))}</code>\n"
        f"• <b>Descrição:</b> {html.escape(atualizado['descricao'])}\n"
        f"• <b>Preço:</b> R$ {calculator.formatar_moeda(float(atualizado['valor_unitario']))} / {html.escape(atualizado['un'])}",
        reply_markup=_teclado_catalogo_acoes(bool(catalogo)),
    )
    return ConversationHandler.END


async def cmd_historico(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _usuario_autorizado(update):
        await _negar_acesso(update)
        return

    texto, teclado = _montar_historico_view(_uid(update))
    await update.message.reply_html(texto, reply_markup=teclado)


async def cmd_pdf(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _usuario_autorizado(update):
        await _negar_acesso(update)
        return

    if not context.args:
        await update.message.reply_html("ℹ️ Informe o número do orçamento. Exemplo: <code>/pdf 1</code>")
        return

    await _enviar_pdf_salvo(update.message, context.args[0], user_id=_uid(update))


async def cmd_status(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _usuario_autorizado(update):
        await _negar_acesso(update)
        return

    aguarde = await update.message.reply_html("🔎 Testando conectividade e latência das integrações...")
    texto_status = await _montar_status_texto(_uid(update))
    await aguarde.edit_text(texto_status, parse_mode="HTML", reply_markup=_teclado_voltar_menu())


# ==============================================================================
# Fluxo Guiado de Criação de Orçamento (/novo)
# ==============================================================================


def _teclado_empresa_novo(tem_empresa_salva: bool) -> InlineKeyboardMarkup:
    botoes = []
    if tem_empresa_salva:
        botoes.append([InlineKeyboardButton("✅ Usar esta empresa", callback_data="novo_emp_confirmar")])
    botoes.append([InlineKeyboardButton("⏭️ Sem cabeçalho de empresa", callback_data="novo_emp_pular")])
    botoes.append([InlineKeyboardButton("❌ Cancelar", callback_data="cancelar_fluxo")])
    return InlineKeyboardMarkup(botoes)


def _texto_passo_cliente() -> str:
    return (
        "👤 <b>Novo Orçamento — Passo 2/3 (Cliente)</b>\n\n"
        "Envie o <b>CNPJ</b> (14 dígitos) ou o <b>CEP</b> (8 dígitos) do <b>cliente</b> para "
        "preenchimento automático via API (BrasilAPI / ViaCEP).\n\n"
        "<i>Ou clique em Pular para digitar apenas o nome / deixar em branco.</i>"
    )


async def iniciar_novo(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not _usuario_autorizado(update):
        await _negar_acesso(update)
        return ConversationHandler.END

    empresa_salva = database.obter_empresa(user_id=_uid(update))
    context.user_data["empresa"] = dict(empresa_salva)
    context.user_data["cliente"] = {}
    context.user_data["itens"] = []

    tem_empresa = bool(empresa_salva.get("empresa_nome") or empresa_salva.get("empresa_cnpj"))

    if tem_empresa:
        linhas_emp = ["🏢 <b>Novo Orçamento — Passo 1/3 (Empresa Emissora)</b>\n", "Empresa atual salva para o cabeçalho do PDF:"]
        for chave in ("empresa_nome", "empresa_cnpj", "empresa_end", "empresa_bairro", "empresa_cidade", "empresa_cep", "empresa_fone"):
            val = empresa_salva.get(chave, "").strip()
            if val:
                linhas_emp.append(f"• <b>{CAMPOS_EMPRESA[chave]}:</b> {html.escape(val)}")
        linhas_emp.append(
            "\nClique em <b>✅ Usar esta empresa</b> ou <b>digite outro CNPJ (14 dígitos) / Nome</b> "
            "para trocar o cabeçalho do PDF:"
        )
        texto = "\n".join(linhas_emp)
    else:
        texto = (
            "🏢 <b>Novo Orçamento — Passo 1/3 (Empresa Emissora)</b>\n\n"
            "Informe os dados da <b>empresa que está emitindo o orçamento</b> (cabeçalho do PDF):\n"
            "• Envie o <b>CNPJ (14 dígitos)</b> para preencher tudo automaticamente via API;\n"
            "• Ou digite o <b>Nome da Empresa</b> diretamente.\n\n"
            "<i>Nenhuma informação de exemplo será colocada no PDF — apenas o que você informar aqui.</i>"
        )

    teclado = _teclado_empresa_novo(tem_empresa)
    if update.callback_query:
        await update.callback_query.answer()
        await _responder_callback(update.callback_query, texto, reply_markup=teclado)
    else:
        await update.message.reply_html(texto, reply_markup=teclado)
    return ESTADO_EMPRESA_NOVO


async def receber_empresa_novo(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    texto = (update.message.text or "").strip()
    digitos = "".join(ch for ch in texto if ch.isdigit())

    if len(digitos) == 14:
        status_msg = await update.message.reply_html("🌐 Consultando CNPJ da empresa emissora...")
        resultado = await asyncio.to_thread(api_client.consultar_cnpj, digitos)

        if resultado["ok"]:
            d = resultado["dados"]
            emp_atualizada = database.salvar_empresa(
                {
                    "empresa_nome": d["cliente_nome"],
                    "empresa_cnpj": d["cliente_cpf"],
                    "empresa_end": d["cliente_end"],
                    "empresa_bairro": d["cliente_bairro"],
                    "empresa_cidade": d["cliente_cidade"],
                    "empresa_cep": d["cliente_cep"],
                    "empresa_fone": d["cliente_fone"],
                },
                user_id=_uid(update),
            )
            context.user_data["empresa"] = dict(emp_atualizada)
            await status_msg.edit_text(
                f"✅ <b>Empresa emissora preenchida via {html.escape(resultado['origem_api'])}!</b>\n"
                f"• <b>Razão Social:</b> {html.escape(emp_atualizada['empresa_nome'])}\n"
                f"• <b>CNPJ:</b> {html.escape(emp_atualizada['empresa_cnpj'])}\n"
                f"• <b>Endereço:</b> {html.escape(emp_atualizada['empresa_end'] or 'N/I')}\n"
                f"• <b>Cidade:</b> {html.escape(emp_atualizada['empresa_cidade'] or 'N/I')}\n\n"
                + _texto_passo_cliente(),
                parse_mode="HTML",
                reply_markup=_teclado_documento(),
            )
            return ESTADO_DOCUMENTO

        await status_msg.edit_text(
            f"⚠️ {html.escape(resultado['erro'])}\n\n"
            "Digite outro CNPJ (14 dígitos), digite o nome da empresa manualmente ou clique abaixo:",
            parse_mode="HTML",
            reply_markup=_teclado_empresa_novo(bool(context.user_data.get("empresa", {}).get("empresa_nome"))),
        )
        return ESTADO_EMPRESA_NOVO

    if texto:
        emp_manual = {k: "" for k in config.EMPRESA_CONFIG}
        emp_manual["empresa_nome"] = texto.upper()
        emp_salva = database.salvar_empresa(emp_manual, user_id=_uid(update))
        context.user_data["empresa"] = dict(emp_salva)
        await update.message.reply_html(
            f"✅ <b>Empresa emissora definida:</b> {html.escape(emp_salva['empresa_nome'])}\n"
            "<i>(Para completar telefone/endereço/IE depois, use /empresa.)</i>\n\n"
            + _texto_passo_cliente(),
            reply_markup=_teclado_documento(),
        )
        return ESTADO_DOCUMENTO

    await update.message.reply_html(
        "⚠️ Envie um CNPJ (14 dígitos), o nome da empresa ou clique em Pular.",
        reply_markup=_teclado_empresa_novo(bool(context.user_data.get("empresa", {}).get("empresa_nome"))),
    )
    return ESTADO_EMPRESA_NOVO


async def callback_novo_emp_confirmar(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    await _responder_callback(query, _texto_passo_cliente(), reply_markup=_teclado_documento())
    return ESTADO_DOCUMENTO


async def callback_novo_emp_pular(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    context.user_data["empresa"] = {k: "" for k in config.EMPRESA_CONFIG}
    await _responder_callback(query, _texto_passo_cliente(), reply_markup=_teclado_documento())
    return ESTADO_DOCUMENTO


async def receber_documento(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    texto = (update.message.text or "").strip()
    digitos = "".join(ch for ch in texto if ch.isdigit())

    if len(digitos) == 14:
        status_msg = await update.message.reply_html("🌐 Consultando CNPJ na <b>BrasilAPI</b>...")
        resultado = await asyncio.to_thread(api_client.consultar_cnpj, digitos)

        if resultado["ok"]:
            dados = resultado["dados"]
            context.user_data["cliente"] = dados
            resumo, teclado_opc = _montar_passo_opcionais_cliente(
                dados,
                titulo=f"✅ <b>Cliente localizado via {html.escape(resultado['origem_api'])}!</b>",
            )
            await status_msg.edit_text(resumo, parse_mode="HTML", reply_markup=teclado_opc)
            return ESTADO_ITENS

        await status_msg.edit_text(
            f"⚠️ <b>Falha na consulta de CNPJ:</b> {html.escape(resultado['erro'])}\n\n"
            "Você pode digitar outro CNPJ/CEP ou clicar em <b>Pular</b> para seguir manualmente.",
            parse_mode="HTML",
            reply_markup=_teclado_documento(),
        )
        return ESTADO_DOCUMENTO

    if len(digitos) == 8:
        status_msg = await update.message.reply_html("🌐 Consultando CEP (<b>BrasilAPI</b> / fallback <b>ViaCEP</b>)...")
        resultado = await asyncio.to_thread(api_client.consultar_cep, digitos)

        if resultado["ok"]:
            dados = resultado["dados"]
            context.user_data["cliente"].update(dados)
            await status_msg.edit_text(
                f"✅ <b>Endereço localizado via {html.escape(resultado['origem_api'])}!</b>\n\n"
                f"• <b>Logradouro:</b> {html.escape(dados['cliente_end'] or 'N/I')}\n"
                f"• <b>Bairro:</b> {html.escape(dados['cliente_bairro'] or 'N/I')}\n"
                f"• <b>Cidade:</b> {html.escape(dados['cliente_cidade'] or 'N/I')}\n"
                f"• <b>CEP:</b> {html.escape(dados['cliente_cep'])}\n\n"
                "👤 <b>Passo 2/3:</b> Digite o <b>nome do cliente</b> (ou clique no botão abaixo):",
                parse_mode="HTML",
                reply_markup=_teclado_nome_cliente(),
            )
            return ESTADO_NOME_CLIENTE

        await status_msg.edit_text(
            f"⚠️ <b>Falha na consulta de CEP:</b> {html.escape(resultado['erro'])}\n\n"
            "Tente outro CEP/CNPJ ou clique em <b>Pular</b> para continuar manualmente.",
            parse_mode="HTML",
            reply_markup=_teclado_documento(),
        )
        return ESTADO_DOCUMENTO

    await update.message.reply_html(
        "⚠️ Digite um <b>CNPJ (14 dígitos)</b> ou um <b>CEP (8 dígitos)</b>, "
        "ou clique em <b>Pular</b> para preenchimento manual.",
        reply_markup=_teclado_documento(),
    )
    return ESTADO_DOCUMENTO


async def callback_pular_doc(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    await query.edit_message_text(
        "👤 <b>Passo 2/3 — Nome do Cliente</b>\n\n"
        "Digite o nome do cliente (ex.: <i>João Silva</i>) ou clique no botão abaixo:",
        parse_mode="HTML",
        reply_markup=_teclado_nome_cliente(),
    )
    return ESTADO_NOME_CLIENTE


async def receber_nome_cliente(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    nome = (update.message.text or "").strip()
    if not nome:
        await update.message.reply_html("Digite um nome válido ou clique em 'Consumidor Final'.")
        return ESTADO_NOME_CLIENTE

    cliente = context.user_data.setdefault("cliente", {})
    cliente["cliente_nome"] = nome
    texto, teclado = _montar_passo_opcionais_cliente(
        cliente,
        titulo=f"✅ <b>Cliente definido: {html.escape(nome)}</b>",
    )
    await update.message.reply_html(texto, reply_markup=teclado)
    return ESTADO_ITENS


async def callback_nome_consumidor(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    cliente = context.user_data.setdefault("cliente", {})
    cliente["cliente_nome"] = "CONSUMIDOR FINAL"
    texto, teclado = _montar_passo_opcionais_cliente(
        cliente,
        titulo="✅ <b>Cliente definido: CONSUMIDOR FINAL</b>",
    )
    await query.edit_message_text(texto, parse_mode="HTML", reply_markup=teclado)
    return ESTADO_ITENS


async def receber_item(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    texto = (update.message.text or "").strip()
    texto_lower = texto.lower()

    # Permite finalizar digitando "pronto" além do botão inline
    if texto_lower in ("pronto", "finalizar", "gerar", "fim"):
        return await _gerar_e_enviar_orcamento(update, context)

    # Permite remover por texto: "remover" (último item) ou "remover 2" (item #2)
    if texto_lower == "remover" or texto_lower.startswith("remover "):
        itens: list[dict[str, Any]] = context.user_data.get("itens", [])
        if not itens:
            await update.message.reply_html(
                "⚠️ Não há nenhum item no orçamento para remover.",
                reply_markup=_teclado_itens(False),
            )
            return ESTADO_ITENS

        partes = texto_lower.split()
        if len(partes) == 1:
            indice = len(itens) - 1
        elif len(partes) == 2 and partes[1].isdigit():
            indice = int(partes[1]) - 1
        else:
            await update.message.reply_html(
                "⚠️ Use <code>remover</code> (apaga o último) ou <code>remover 2</code> (apaga o item #2).",
                reply_markup=_teclado_itens(True),
            )
            return ESTADO_ITENS

        if indice < 0 or indice >= len(itens):
            await update.message.reply_html(
                f"⚠️ Item #{indice + 1} não existe. Você tem {len(itens)} item(ns) no orçamento.",
                reply_markup=_teclado_itens(True),
            )
            return ESTADO_ITENS

        removido = itens.pop(indice)
        resumo = _montar_resumo_parcial(itens) if itens else "📭 O orçamento está vazio agora."
        await update.message.reply_html(
            f"🗑️ <b>Item removido:</b> {html.escape(removido['descricao'])}\n\n"
            f"{resumo}\n\n"
            "Envie outro item ou clique em um botão abaixo.",
            reply_markup=_teclado_itens(bool(itens)),
        )
        return ESTADO_ITENS

    catalogo = _obter_catalogo(_uid(update))
    item, erro = calculator.interpretar_entrada_item(texto, catalogo)
    if erro or not item:
        await update.message.reply_html(
            f"⚠️ {erro}",
            reply_markup=_teclado_itens(bool(context.user_data.get("itens"))),
        )
        return ESTADO_ITENS

    itens = context.user_data.setdefault("itens", [])
    itens.append(item)

    val_item = item["qtde"] * item["valor_unitario"]
    await update.message.reply_html(
        f"➕ <b>Item #{len(itens)} adicionado:</b>\n"
        f"{html.escape(item['descricao'])}\n"
        f"{calculator.formatar_qtd(item['qtde'])} {html.escape(item['un'])} × "
        f"R$ {calculator.formatar_moeda(item['valor_unitario'])} = "
        f"<b>R$ {calculator.formatar_moeda(val_item)}</b>\n\n"
        f"{_montar_resumo_parcial(itens)}\n\n"
        "Envie outro item ou clique em <b>✅ Gerar PDF</b>.",
        reply_markup=_teclado_itens(True),
    )
    return ESTADO_ITENS


async def callback_gerenciar_itens(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    itens: list[dict[str, Any]] = context.user_data.get("itens", [])
    texto, teclado = _montar_view_remover_itens(itens)
    await _responder_callback(query, texto, reply_markup=teclado)
    return ESTADO_ITENS


async def callback_remover_item(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    itens: list[dict[str, Any]] = context.user_data.get("itens", [])
    idx_str = (query.data or "").replace("remover_item_", "", 1)

    if idx_str.isdigit():
        idx = int(idx_str)
        if 0 <= idx < len(itens):
            removido = itens.pop(idx)
            await query.answer(f"Removido: {removido['descricao'][:40]}")
        else:
            await query.answer("Item já removido.")
    else:
        await query.answer()

    texto, teclado = _montar_view_remover_itens(itens)
    await _responder_callback(query, texto, reply_markup=teclado)
    return ESTADO_ITENS


async def callback_limpar_itens(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    context.user_data["itens"] = []
    await query.answer("Todos os itens foram removidos.")
    texto, teclado = _montar_view_remover_itens([])
    await _responder_callback(query, texto, reply_markup=teclado)
    return ESTADO_ITENS


async def callback_voltar_itens(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    context.user_data.pop("editando_idx", None)
    context.user_data.pop("editando_campo", None)
    itens: list[dict[str, Any]] = context.user_data.get("itens", [])
    resumo = _montar_resumo_parcial(itens) + "\n\n" if itens else ""
    await _responder_callback(
        query,
        "📦 <b>Adicionar Itens ao Orçamento</b>\n\n"
        f"{resumo}"
        "• Do catálogo: <code>01 3</code> (código + quantidade)\n"
        "• Item avulso: <code>Descrição; qtde; valor</code>",
        reply_markup=_teclado_itens(bool(itens)),
    )
    return ESTADO_ITENS


async def callback_editar_item(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    itens: list[dict[str, Any]] = context.user_data.get("itens", [])
    idx_str = (query.data or "").replace("editar_item_", "", 1)

    if not idx_str.isdigit() or not (0 <= int(idx_str) < len(itens)):
        await query.answer("Item não encontrado.")
        texto, teclado = _montar_view_remover_itens(itens)
        await _responder_callback(query, texto, reply_markup=teclado)
        return ESTADO_ITENS

    idx = int(idx_str)
    item = itens[idx]
    context.user_data["editando_idx"] = idx
    await query.answer()

    val_item = item["qtde"] * item["valor_unitario"]
    await _responder_callback(
        query,
        f"✏️ <b>Editando Item #{idx + 1}</b>\n\n"
        f"• <b>Código:</b> <code>{html.escape(str(item.get('codigo', '')))}</code>\n"
        f"• <b>Descrição:</b> {html.escape(str(item['descricao']))}\n"
        f"• <b>Quantidade:</b> {calculator.formatar_qtd(item['qtde'])} {html.escape(item['un'])}\n"
        f"• <b>Valor Unitário:</b> R$ {calculator.formatar_moeda(item['valor_unitario'])}\n"
        f"• <b>Subtotal:</b> R$ {calculator.formatar_moeda(val_item)}\n\n"
        "O que você deseja alterar?",
        reply_markup=_teclado_escolher_campo_edicao(),
    )
    return ESTADO_ITENS


async def callback_escolher_campo_edicao(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    campo = (query.data or "").replace("editar_campo_", "", 1)
    idx = context.user_data.get("editando_idx")
    itens: list[dict[str, Any]] = context.user_data.get("itens", [])

    if idx is None or not (0 <= idx < len(itens)):
        texto, teclado = _montar_view_remover_itens(itens)
        await _responder_callback(query, texto, reply_markup=teclado)
        return ESTADO_ITENS

    context.user_data["editando_campo"] = campo
    item = itens[idx]

    prompts = {
        "qtde": (
            f"🔢 Digite a <b>nova quantidade</b> para o item #{idx + 1} "
            f"(<i>{html.escape(str(item['descricao']))}</i>):\n"
            f"Atual: <code>{calculator.formatar_qtd(item['qtde'])}</code> • Ex.: <code>5</code>"
        ),
        "valor": (
            f"💰 Digite o <b>novo valor unitário</b> para o item #{idx + 1} "
            f"(<i>{html.escape(str(item['descricao']))}</i>):\n"
            f"Atual: <code>R$ {calculator.formatar_moeda(item['valor_unitario'])}</code> • Ex.: <code>129,90</code>"
        ),
        "desc": (
            f"📝 Digite a <b>nova descrição</b> para o item #{idx + 1}:\n"
            f"Atual: <i>{html.escape(str(item['descricao']))}</i>"
        ),
        "codigo": (
            f"🏷️ Digite o <b>novo código do produto</b> para o item #{idx + 1}:\n"
            f"Atual: <code>{html.escape(str(item.get('codigo', '')))}</code> • Ex.: <code>7890001000099</code>"
        ),
    }

    teclado_voltar = InlineKeyboardMarkup(
        [[InlineKeyboardButton("⬅️ Cancelar Edição", callback_data="gerenciar_itens")]]
    )
    await _responder_callback(query, prompts.get(campo, prompts["qtde"]), reply_markup=teclado_voltar)
    return ESTADO_EDITAR_ITEM


async def receber_valor_edicao(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    texto = (update.message.text or "").strip()
    idx = context.user_data.get("editando_idx")
    campo = context.user_data.get("editando_campo")
    itens: list[dict[str, Any]] = context.user_data.get("itens", [])

    if idx is None or not (0 <= idx < len(itens)) or not campo:
        await update.message.reply_html(
            "⚠️ Sessão de edição expirada. Voltando aos itens.",
            reply_markup=_teclado_itens(bool(itens)),
        )
        return ESTADO_ITENS

    item = itens[idx]
    teclado_cancelar = InlineKeyboardMarkup(
        [[InlineKeyboardButton("⬅️ Cancelar Edição", callback_data="gerenciar_itens")]]
    )

    if campo == "qtde":
        try:
            nova_qtde = calculator._parse_numero(texto)
            if nova_qtde <= 0:
                raise ValueError("quantidade <= 0")
        except ValueError:
            await update.message.reply_html(
                "⚠️ Quantidade inválida. Digite um número maior que zero (ex.: <code>3</code> ou <code>1,5</code>).",
                reply_markup=teclado_cancelar,
            )
            return ESTADO_EDITAR_ITEM
        item["qtde"] = nova_qtde

    elif campo == "valor":
        try:
            novo_valor = calculator._parse_numero(texto)
            if novo_valor < 0:
                raise ValueError("valor < 0")
        except ValueError:
            await update.message.reply_html(
                "⚠️ Valor inválido. Digite um preço válido (ex.: <code>149,90</code>).",
                reply_markup=teclado_cancelar,
            )
            return ESTADO_EDITAR_ITEM
        item["valor_unitario"] = novo_valor

    elif campo == "desc":
        if not texto:
            await update.message.reply_html(
                "⚠️ A descrição não pode ficar vazia. Digite o novo texto:",
                reply_markup=teclado_cancelar,
            )
            return ESTADO_EDITAR_ITEM
        item["descricao"] = texto.upper()

    elif campo == "codigo":
        if not texto:
            await update.message.reply_html(
                "⚠️ O código não pode ficar vazio. Digite o novo código:",
                reply_markup=teclado_cancelar,
            )
            return ESTADO_EDITAR_ITEM
        item["codigo"] = texto[:20]

    context.user_data.pop("editando_idx", None)
    context.user_data.pop("editando_campo", None)

    val_item = item["qtde"] * item["valor_unitario"]
    await update.message.reply_html(
        f"✅ <b>Item #{idx + 1} atualizado com sucesso!</b>\n"
        f"🏷️ Código: <code>{html.escape(str(item.get('codigo', '')))}</code>\n"
        f"{html.escape(str(item['descricao']))}\n"
        f"{calculator.formatar_qtd(item['qtde'])} {html.escape(item['un'])} × "
        f"R$ {calculator.formatar_moeda(item['valor_unitario'])} = "
        f"<b>R$ {calculator.formatar_moeda(val_item)}</b>\n\n"
        f"{_montar_resumo_parcial(itens)}\n\n"
        "Envie outro item ou clique em um botão abaixo.",
        reply_markup=_teclado_itens(True),
    )
    return ESTADO_ITENS


async def callback_mostrar_catalogo(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    catalogo = _obter_catalogo(_uid(update))
    await query.message.reply_html(
        _formatar_texto_catalogo(catalogo),
        reply_markup=_teclado_itens(bool(context.user_data.get("itens"))),
    )
    return ESTADO_ITENS


async def callback_novo_cat_gerenciar(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    context.user_data.pop("novo_cat_codigo", None)
    context.user_data.pop("novo_cat_campo", None)
    catalogo = _obter_catalogo(_uid(update))
    texto, teclado = _montar_view_gerenciar_catalogo(catalogo, em_orcamento=True)
    await _responder_callback(query, texto, reply_markup=teclado)
    return ESTADO_ITENS


async def callback_novo_cat_excluir(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    user_id = _uid(update)
    codigo = (query.data or "").replace("novo_cat_del_", "", 1)
    removido = _excluir_produto(user_id, codigo)
    if removido:
        await query.answer(f"Produto {codigo} excluído do seu catálogo!")
        logger.info("User=%s excluiu produto #%s durante /novo.", user_id, codigo)
    else:
        await query.answer("Produto já foi removido.")

    catalogo = _obter_catalogo(user_id)
    texto, teclado = _montar_view_gerenciar_catalogo(catalogo, em_orcamento=True)
    await _responder_callback(query, texto, reply_markup=teclado)
    return ESTADO_ITENS


async def callback_novo_cat_novo(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    teclado_cancel = InlineKeyboardMarkup(
        [[InlineKeyboardButton("⬅️ Voltar ao Catálogo", callback_data="novo_cat_gerenciar")]]
    )
    await _responder_callback(
        query,
        "➕ <b>Cadastrar Novo Produto no Catálogo</b>\n\n"
        "Envie separado por ponto e vírgula (<code>;</code>):\n"
        "• <code>Descrição; Preço</code> (unidade padrão: UN)\n"
        "• <code>Descrição; Unidade; Preço</code>\n\n"
        "<i>Seu orçamento em andamento será mantido!</i>",
        reply_markup=teclado_cancel,
    )
    return ESTADO_NOVO_CAT_NOVO


async def receber_novo_cat_novo(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    texto = (update.message.text or "").strip()
    teclado_cancel = InlineKeyboardMarkup(
        [[InlineKeyboardButton("⬅️ Voltar ao Catálogo", callback_data="novo_cat_gerenciar")]]
    )

    partes = [p.strip() for p in texto.split(";")]
    if len(partes) == 2:
        descricao, preco_raw = partes
        unidade = "UN"
    elif len(partes) == 3:
        descricao, unidade, preco_raw = partes
        if unidade.isdigit():
            await update.message.reply_html(
                "⚠️ O segundo campo é a <b>Unidade</b> (ex.: <code>UN</code>, <code>KG</code>, <code>MT</code>, <code>CX</code>), "
                "e não a quantidade!\n"
                "Se quiser usar unidade padrão <code>UN</code>, envie apenas:\n"
                "<code>Descrição; Preço</code> (ex.: <code>Fio de Cobre 1kg; 121,90</code>)",
                reply_markup=teclado_cancel,
            )
            return ESTADO_NOVO_CAT_NOVO
    else:
        await update.message.reply_html(
            "⚠️ Formato inválido. Use <code>Descrição; Preço</code> ou <code>Descrição; UN; Preço</code>.",
            reply_markup=teclado_cancel,
        )
        return ESTADO_NOVO_CAT_NOVO

    if not descricao:
        await update.message.reply_html("⚠️ A descrição não pode ficar vazia.", reply_markup=teclado_cancel)
        return ESTADO_NOVO_CAT_NOVO

    try:
        preco = calculator._parse_numero(preco_raw)
        if preco < 0:
            raise ValueError("negativo")
    except ValueError:
        await update.message.reply_html(
            "⚠️ Preço inválido. Ex.: <code>39,90</code>.",
            reply_markup=teclado_cancel,
        )
        return ESTADO_NOVO_CAT_NOVO

    user_id = _uid(update)
    novo = _adicionar_produto(user_id, descricao=descricao, valor_unitario=preco, un=unidade)
    logger.info("User=%s cadastrou produto #%s durante /novo.", user_id, novo["codigo"])

    itens = context.user_data.get("itens", [])
    await update.message.reply_html(
        f"✅ <b>Produto <code>{novo['codigo']}</code> cadastrado no seu catálogo!</b>\n"
        f"{html.escape(novo['descricao'])} — R$ {calculator.formatar_moeda(novo['valor_unitario'])} / {html.escape(novo['un'])}\n\n"
        f"💡 Agora você já pode digitar <code>{novo['codigo']} 1</code> para adicioná-lo ao seu orçamento!",
        reply_markup=_teclado_itens(bool(itens)),
    )
    return ESTADO_ITENS


async def callback_novo_cat_editar_escolher(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    codigo = (query.data or "").replace("novo_cat_edit_", "", 1)

    catalogo = _obter_catalogo(_uid(update))
    produto = next((p for p in catalogo if str(p.get("codigo", "")).zfill(2) == codigo), None)
    if not produto:
        texto, teclado = _montar_view_gerenciar_catalogo(catalogo, em_orcamento=True)
        await _responder_callback(query, texto, reply_markup=teclado)
        return ESTADO_ITENS

    await _responder_callback(
        query,
        f"✏️ <b>Editando Produto <code>{codigo}</code> do Catálogo</b>\n\n"
        f"• <b>Nº no Catálogo:</b> <code>{codigo}</code>\n"
        f"• <b>Código/EAN (PDF):</b> <code>{html.escape(str(produto.get('ean', '')))}</code>\n"
        f"• <b>Descrição:</b> {html.escape(str(produto['descricao']))}\n"
        f"• <b>Preço:</b> R$ {calculator.formatar_moeda(float(produto['valor_unitario']))}\n"
        f"• <b>Unidade:</b> {html.escape(str(produto.get('un', 'UN')))}\n\n"
        "Qual campo você deseja alterar?",
        reply_markup=_teclado_cat_campos(codigo, em_orcamento=True),
    )
    return ESTADO_ITENS


async def callback_novo_cat_editar_campo(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    resto = (query.data or "").replace("novo_cat_campo_", "", 1)
    campo, codigo = resto.rsplit("_", 1)

    context.user_data["novo_cat_codigo"] = codigo
    context.user_data["novo_cat_campo"] = campo

    teclado_cancel = InlineKeyboardMarkup(
        [[InlineKeyboardButton("⬅️ Voltar ao Catálogo", callback_data="novo_cat_gerenciar")]]
    )
    prompts = {
        "codigo": f"🔢 Digite o <b>novo número no catálogo</b> para o produto <code>{codigo}</code> (1 a 3 dígitos, ex.: <code>10</code>):",
        "ean": f"🏷️ Digite o <b>novo Código/EAN (PDF)</b> para o produto <code>{codigo}</code> (ex.: <code>7890001000099</code>):",
        "descricao": f"📝 Digite a <b>nova descrição</b> para o produto <code>{codigo}</code>:",
        "valor_unitario": f"💰 Digite o <b>novo preço</b> para o produto <code>{codigo}</code> (ex.: <code>149,90</code>):",
        "un": f"📦 Digite a <b>nova unidade</b> para o produto <code>{codigo}</code> (ex.: <code>UN</code>, <code>CX</code>):",
    }
    await _responder_callback(query, prompts.get(campo, prompts["descricao"]), reply_markup=teclado_cancel)
    return ESTADO_NOVO_CAT_EDITAR


async def receber_novo_cat_editar_valor(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    texto = (update.message.text or "").strip()
    codigo = context.user_data.get("novo_cat_codigo")
    campo = context.user_data.get("novo_cat_campo")
    teclado_cancel = InlineKeyboardMarkup(
        [[InlineKeyboardButton("⬅️ Voltar ao Catálogo", callback_data="novo_cat_gerenciar")]]
    )

    if not codigo or not campo:
        return ESTADO_ITENS

    valor_validado: Any = texto
    if campo == "valor_unitario":
        try:
            valor_validado = calculator._parse_numero(texto)
            if valor_validado < 0:
                raise ValueError("negativo")
        except ValueError:
            await update.message.reply_html(
                "⚠️ Preço inválido. Digite um valor como <code>149,90</code>.",
                reply_markup=teclado_cancel,
            )
            return ESTADO_NOVO_CAT_EDITAR
    elif not texto:
        await update.message.reply_html("⚠️ O valor não pode ficar vazio.", reply_markup=teclado_cancel)
        return ESTADO_NOVO_CAT_EDITAR

    user_id = _uid(update)
    try:
        atualizado = _editar_produto(user_id, codigo=codigo, campo=campo, novo_valor=valor_validado)
    except ValueError as exc:
        await update.message.reply_html(f"⚠️ {html.escape(str(exc))}", reply_markup=teclado_cancel)
        return ESTADO_NOVO_CAT_EDITAR

    context.user_data.pop("novo_cat_codigo", None)
    context.user_data.pop("novo_cat_campo", None)

    itens = context.user_data.get("itens", [])
    if not atualizado:
        await update.message.reply_html("❌ Produto não encontrado.", reply_markup=_teclado_itens(bool(itens)))
        return ESTADO_ITENS

    logger.info("Produto #%s atualizado no catalogo.json durante /novo (%s).", atualizado["codigo"], campo)
    await update.message.reply_html(
        f"✅ <b>Produto <code>{atualizado['codigo']}</code> atualizado no catálogo!</b>\n"
        f"🏷️ Código/EAN: <code>{html.escape(str(atualizado.get('ean', '')))}</code>\n"
        f"{html.escape(atualizado['descricao'])} — R$ {calculator.formatar_moeda(float(atualizado['valor_unitario']))} / {html.escape(atualizado['un'])}\n\n"
        f"💡 Digite <code>{atualizado['codigo']} 1</code> para adicioná-lo ao seu orçamento ou continue enviando itens.",
        reply_markup=_teclado_itens(bool(itens)),
    )
    return ESTADO_ITENS


async def callback_cli_gerenciar(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    context.user_data.pop("cli_edit_campo", None)
    cliente = context.user_data.setdefault("cliente", {})
    texto, teclado = _montar_view_cliente(cliente)
    await _responder_callback(query, texto, reply_markup=teclado)
    return ESTADO_ITENS


async def callback_cli_campo(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    data_cb = query.data or ""
    if data_cb.startswith("cli_opc_"):
        campo = data_cb.replace("cli_opc_", "", 1)
        context.user_data["cli_origem"] = "opcionais"
        voltar_cb = "cli_voltar_opc"
    else:
        campo = data_cb.replace("cli_campo_", "", 1)
        context.user_data["cli_origem"] = "gerenciar"
        voltar_cb = "cli_gerenciar"

    context.user_data["cli_edit_campo"] = campo
    rotulo = CAMPOS_CLIENTE.get(campo, campo)
    atual = str(context.user_data.get("cliente", {}).get(campo, "")).strip()

    dicas = {
        "cliente_cpf": "Ex.: <code>123.456.789-00</code> ou só os 11 dígitos",
        "cliente_fone": "Ex.: <code>(53) 99999-0000</code>",
        "cliente_email": "Ex.: <code>cliente@email.com</code>",
        "cliente_ie": "Ex.: <code>093/0123456</code> ou <code>ISENTO</code>",
    }
    dica_txt = f"\n{dicas[campo]}" if campo in dicas else ""

    teclado = InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Voltar", callback_data=voltar_cb)]])
    await _responder_callback(
        query,
        f"✏️ Digite o valor para <b>{rotulo}</b>:{dica_txt}\n"
        f"Atual: <code>{html.escape(atual) if atual else '(não informado)'}</code>\n\n"
        "<i>Envie <code>-</code> para limpar o campo.</i>",
        reply_markup=teclado,
    )
    return ESTADO_EDITAR_CLIENTE


async def callback_cli_voltar_opc(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer()
    context.user_data.pop("cli_edit_campo", None)
    cliente = context.user_data.setdefault("cliente", {})
    texto, teclado = _montar_passo_opcionais_cliente(cliente, titulo="👤 <b>Dados do Cliente</b>")
    await _responder_callback(query, texto, reply_markup=teclado)
    return ESTADO_ITENS


async def receber_cli_campo(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    campo = context.user_data.pop("cli_edit_campo", None)
    origem = context.user_data.pop("cli_origem", "gerenciar")
    cliente = context.user_data.setdefault("cliente", {})
    if not campo or campo not in CAMPOS_CLIENTE:
        texto, teclado = _montar_view_cliente(cliente)
        await update.message.reply_html(texto, reply_markup=teclado)
        return ESTADO_ITENS

    valor = (update.message.text or "").strip()
    if valor == "-":
        cliente[campo] = ""
    elif campo == "cliente_cpf":
        cliente[campo] = _formatar_cpf_cnpj_opcional(valor)
    else:
        cliente[campo] = valor

    if origem == "opcionais":
        texto, teclado = _montar_passo_opcionais_cliente(
            cliente,
            titulo=f"✅ <b>{CAMPOS_CLIENTE[campo]} salvo!</b>",
        )
        await update.message.reply_html(texto, reply_markup=teclado)
    else:
        texto, teclado = _montar_view_cliente(cliente)
        await update.message.reply_html(
            f"✅ <b>{CAMPOS_CLIENTE[campo]}</b> atualizado!\n\n{texto}",
            reply_markup=teclado,
        )
    return ESTADO_ITENS


async def callback_finalizar_pdf(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    await query.answer("Gerando PDF...")
    return await _gerar_e_enviar_orcamento(update, context)


async def _gerar_e_enviar_orcamento(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Processa regras de negócio, gera o PDF, salva no SQLite, envia no Telegram e notifica Discord."""
    itens = context.user_data.get("itens", [])
    destino = update.callback_query.message if update.callback_query else update.message

    if not itens:
        await destino.reply_html(
            "⚠️ Adicione pelo menos <b>1 item</b> antes de gerar o PDF.",
            reply_markup=_teclado_itens(False),
        )
        return ESTADO_ITENS

    aviso = await destino.reply_html("⚙️ Processando regras de negócio e gerando PDF A4...")

    user_id = _uid(update)
    cliente = context.user_data.get("cliente", {})
    empresa = context.user_data.get("empresa")
    if empresa is None:
        empresa = database.obter_empresa(user_id=user_id)
    numero = database.obter_proximo_numero(user_id=user_id)
    orcamento = calculator.montar_orcamento(
        numero=numero,
        cliente=cliente,
        itens_brutos=itens,
        empresa=empresa,
    )

    # Gera o PDF 100% em memória RAM (zero arquivos salvos no disco do servidor)
    pdf_filename = f"Orcamento_{numero}.pdf"
    pdf_bytes = pdf_engine.generate_pdf_bytes(orcamento)
    arquivo_memoria = io.BytesIO(pdf_bytes)
    arquivo_memoria.name = pdf_filename

    # Notificação opcional no Discord (em thread separada, sem bloquear o bot)
    res_discord = await asyncio.to_thread(api_client.enviar_notificacao_discord, orcamento)

    desconto_linha = (
        f"🏷️ Desconto ({orcamento['desconto_pct']:.0f}%): -R$ {orcamento['desconto_rs']}\n"
        if orcamento["desconto_pct"] > 0
        else ""
    )
    discord_linha = "\n📣 Log de auditoria enviado ao Discord." if res_discord.get("enviado") else ""
    emp_linha = f"🏢 Emissor: {orcamento['empresa_nome']}\n" if orcamento.get("empresa_nome") else ""

    legenda = (
        f"✅ Orçamento #{numero} gerado com sucesso!\n"
        f"{emp_linha}"
        f"👤 Cliente: {orcamento['cliente_nome'] or 'Não informado'}\n"
        f"📦 Itens: {orcamento['qtd_itens']} (Qtd. total: {orcamento['qtd_total_itens']})\n"
        f"💵 Subtotal: R$ {orcamento['subtotal_rs']}\n"
        f"{desconto_linha}"
        f"💰 Valor Total: R$ {orcamento['valor_total_rs']}"
        f"{discord_linha}"
    )

    msg_enviada = await destino.reply_document(
        document=arquivo_memoria,
        filename=pdf_filename,
        caption=legenda,
        reply_markup=_teclado_voltar_menu(),
    )
    file_id = msg_enviada.document.file_id if msg_enviada and msg_enviada.document else ""

    database.salvar_orcamento(
        orcamento=orcamento,
        telegram_user_id=user_id,
        telegram_file_id=file_id,
    )

    await aviso.delete()
    context.user_data.clear()
    logger.info("User=%s gerou orçamento #%s em memória (total R$ %s).", user_id, numero, orcamento["valor_total_rs"])
    return ConversationHandler.END


async def cancelar_fluxo(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data.clear()
    if update.callback_query:
        await update.callback_query.answer("Cancelado.")
        await update.callback_query.edit_message_text(
            "❌ Criação de orçamento cancelada.",
            reply_markup=_teclado_voltar_menu(),
        )
    elif update.message:
        await update.message.reply_html(
            "❌ Criação de orçamento cancelada.",
            reply_markup=_teclado_voltar_menu(),
        )
    return ConversationHandler.END


async def tratar_erro_global(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Tratamento global de exceções para evitar quedas silenciosas do bot."""
    logger.exception("Exceção não tratada durante atualização do Telegram:", exc_info=context.error)
    if isinstance(update, Update) and update.effective_message:
        try:
            await update.effective_message.reply_html(
                "⚠️ Ocorreu um erro interno inesperado. O incidente foi registrado nos logs.\n"
                "Tente novamente ou use /cancelar."
            )
        except Exception:
            pass


async def registrar_comandos_menu(application: Application) -> None:
    """Registra o menu de comandos (/) diretamente na interface do Telegram."""
    comandos = [
        BotCommand("novo", "Criar um novo orçamento em PDF"),
        BotCommand("empresa", "Configurar dados da empresa no PDF"),
        BotCommand("catalogo", "Listar e editar produtos do catálogo"),
        BotCommand("historico", "Ver os últimos 5 orçamentos gerados"),
        BotCommand("pdf", "Reenviar um PDF salvo (ex: /pdf 1)"),
        BotCommand("config", "Configurações e limpeza de dados"),
        BotCommand("status", "Testar saúde e latência das APIs"),
        BotCommand("tutorial", "Ver guia interativo passo a passo"),
        BotCommand("cancelar", "Cancelar operação em andamento"),
    ]
    await application.bot.set_my_commands(comandos)
    logger.info("Menu de comandos (/) registrado no Telegram.")


def main() -> None:
    configurar_logs()

    if not config.TELEGRAM_BOT_TOKEN or config.TELEGRAM_BOT_TOKEN == "seu_token_do_botfather_aqui":
        logger.error(
            "TELEGRAM_BOT_TOKEN não configurado! Copie .env.example para .env e insira o token do @BotFather."
        )
        sys.exit(1)

    database.init_db()
    logger.info("Banco de dados SQLite inicializado em: %s", config.DB_PATH)
    logger.info("Iniciando OrçaBot via Long Polling (Telegram Bot API)...")

    app = (
        Application.builder()
        .token(config.TELEGRAM_BOT_TOKEN)
        .post_init(registrar_comandos_menu)
        .build()
    )

    conversa_novo = ConversationHandler(
        entry_points=[
            CommandHandler("novo", iniciar_novo),
            CallbackQueryHandler(iniciar_novo, pattern="^menu_novo$"),
        ],
        states={
            ESTADO_EMPRESA_NOVO: [
                CallbackQueryHandler(callback_novo_emp_confirmar, pattern="^novo_emp_confirmar$"),
                CallbackQueryHandler(callback_novo_emp_pular, pattern="^novo_emp_pular$"),
                CallbackQueryHandler(cancelar_fluxo, pattern="^cancelar_fluxo$"),
                MessageHandler(filters.TEXT & ~filters.COMMAND, receber_empresa_novo),
            ],
            ESTADO_DOCUMENTO: [
                CallbackQueryHandler(callback_pular_doc, pattern="^pular_doc$"),
                CallbackQueryHandler(cancelar_fluxo, pattern="^cancelar_fluxo$"),
                MessageHandler(filters.TEXT & ~filters.COMMAND, receber_documento),
            ],
            ESTADO_NOME_CLIENTE: [
                CallbackQueryHandler(callback_nome_consumidor, pattern="^nome_consumidor$"),
                CallbackQueryHandler(cancelar_fluxo, pattern="^cancelar_fluxo$"),
                MessageHandler(filters.TEXT & ~filters.COMMAND, receber_nome_cliente),
            ],
            ESTADO_ITENS: [
                CallbackQueryHandler(callback_mostrar_catalogo, pattern="^mostrar_catalogo$"),
                CallbackQueryHandler(callback_novo_cat_gerenciar, pattern="^novo_cat_gerenciar$"),
                CallbackQueryHandler(callback_novo_cat_novo, pattern="^novo_cat_novo$"),
                CallbackQueryHandler(callback_novo_cat_excluir, pattern=r"^novo_cat_del_\d+$"),
                CallbackQueryHandler(callback_novo_cat_editar_escolher, pattern=r"^novo_cat_edit_\d+$"),
                CallbackQueryHandler(
                    callback_novo_cat_editar_campo,
                    pattern=r"^novo_cat_campo_(codigo|ean|descricao|valor_unitario|un)_\d+$",
                ),
                CallbackQueryHandler(callback_gerenciar_itens, pattern="^gerenciar_itens$"),
                CallbackQueryHandler(callback_cli_gerenciar, pattern="^cli_gerenciar$"),
                CallbackQueryHandler(callback_cli_voltar_opc, pattern="^cli_voltar_opc$"),
                CallbackQueryHandler(callback_cli_campo, pattern=r"^cli_(campo|opc)_cliente_[a-z]+$"),
                CallbackQueryHandler(callback_editar_item, pattern=r"^editar_item_\d+$"),
                CallbackQueryHandler(callback_escolher_campo_edicao, pattern="^editar_campo_(qtde|valor|desc|codigo)$"),
                CallbackQueryHandler(callback_remover_item, pattern=r"^remover_item_\d+$"),
                CallbackQueryHandler(callback_limpar_itens, pattern="^limpar_itens$"),
                CallbackQueryHandler(callback_voltar_itens, pattern="^voltar_itens$"),
                CallbackQueryHandler(callback_finalizar_pdf, pattern="^finalizar_pdf$"),
                CallbackQueryHandler(cancelar_fluxo, pattern="^cancelar_fluxo$"),
                MessageHandler(filters.TEXT & ~filters.COMMAND, receber_item),
            ],
            ESTADO_EDITAR_ITEM: [
                CallbackQueryHandler(callback_gerenciar_itens, pattern="^gerenciar_itens$"),
                CallbackQueryHandler(cancelar_fluxo, pattern="^cancelar_fluxo$"),
                MessageHandler(filters.TEXT & ~filters.COMMAND, receber_valor_edicao),
            ],
            ESTADO_EDITAR_CLIENTE: [
                CallbackQueryHandler(callback_cli_gerenciar, pattern="^cli_gerenciar$"),
                CallbackQueryHandler(callback_cli_voltar_opc, pattern="^cli_voltar_opc$"),
                CallbackQueryHandler(cancelar_fluxo, pattern="^cancelar_fluxo$"),
                MessageHandler(filters.TEXT & ~filters.COMMAND, receber_cli_campo),
            ],
            ESTADO_NOVO_CAT_NOVO: [
                CallbackQueryHandler(callback_novo_cat_gerenciar, pattern="^novo_cat_gerenciar$"),
                CallbackQueryHandler(cancelar_fluxo, pattern="^cancelar_fluxo$"),
                MessageHandler(filters.TEXT & ~filters.COMMAND, receber_novo_cat_novo),
            ],
            ESTADO_NOVO_CAT_EDITAR: [
                CallbackQueryHandler(callback_novo_cat_gerenciar, pattern="^novo_cat_gerenciar$"),
                CallbackQueryHandler(cancelar_fluxo, pattern="^cancelar_fluxo$"),
                MessageHandler(filters.TEXT & ~filters.COMMAND, receber_novo_cat_editar_valor),
            ],
        },
        fallbacks=[
            CommandHandler("cancelar", cancelar_fluxo),
            CommandHandler("start", cmd_start),
        ],
    )

    conversa_empresa = ConversationHandler(
        entry_points=[
            CallbackQueryHandler(callback_emp_cnpj_api, pattern="^emp_cnpj_api$"),
            CallbackQueryHandler(callback_emp_campo, pattern=r"^emp_campo_[a-z_]+$"),
        ],
        states={
            ESTADO_EMP_CNPJ: [
                CallbackQueryHandler(callback_emp_editar_menu, pattern="^emp_editar_menu$"),
                MessageHandler(filters.TEXT & ~filters.COMMAND, receber_emp_cnpj),
            ],
            ESTADO_EMP_CAMPO: [
                CallbackQueryHandler(callback_emp_editar_menu, pattern="^emp_editar_menu$"),
                MessageHandler(filters.TEXT & ~filters.COMMAND, receber_emp_campo),
            ],
        },
        fallbacks=[
            CommandHandler("cancelar", cancelar_fluxo),
            CommandHandler("start", cmd_start),
        ],
    )

    conversa_catalogo = ConversationHandler(
        entry_points=[
            CallbackQueryHandler(callback_cat_novo, pattern="^cat_novo$"),
            CallbackQueryHandler(
                callback_cat_editar_campo,
                pattern=r"^cat_campo_(codigo|ean|descricao|valor_unitario|un)_\d+$",
            ),
        ],
        states={
            ESTADO_CAT_NOVO: [
                CallbackQueryHandler(callback_cat_gerenciar, pattern="^cat_gerenciar$"),
                MessageHandler(filters.TEXT & ~filters.COMMAND, receber_cat_novo),
            ],
            ESTADO_CAT_EDITAR_VALOR: [
                CallbackQueryHandler(callback_cat_gerenciar, pattern="^cat_gerenciar$"),
                MessageHandler(filters.TEXT & ~filters.COMMAND, receber_cat_editar_valor),
            ],
        },
        fallbacks=[
            CommandHandler("cancelar", cancelar_fluxo),
            CommandHandler("start", cmd_start),
        ],
    )

    app.add_handler(conversa_novo)
    app.add_handler(conversa_empresa)
    app.add_handler(conversa_catalogo)
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("empresa", cmd_empresa))
    app.add_handler(CommandHandler("config", cmd_config))
    app.add_handler(CommandHandler("tutorial", cmd_tutorial))
    app.add_handler(CommandHandler("ajuda", cmd_tutorial))
    app.add_handler(CommandHandler("catalogo", cmd_catalogo))
    app.add_handler(CommandHandler("historico", cmd_historico))
    app.add_handler(CommandHandler("pdf", cmd_pdf))
    app.add_handler(CommandHandler("status", cmd_status))
    app.add_handler(CallbackQueryHandler(callback_emp_editar_menu, pattern="^emp_editar_menu$"))
    app.add_handler(CallbackQueryHandler(callback_emp_limpar, pattern="^emp_limpar$"))
    app.add_handler(CallbackQueryHandler(callback_cat_gerenciar, pattern="^cat_gerenciar$"))
    app.add_handler(CallbackQueryHandler(callback_cat_excluir, pattern=r"^cat_del_\d+$"))
    app.add_handler(CallbackQueryHandler(callback_cat_editar_escolher, pattern=r"^cat_edit_\d+$"))
    app.add_handler(
        CallbackQueryHandler(
            callback_menu,
            pattern="^(menu_principal|menu_empresa|menu_config|menu_catalogo|menu_historico|menu_status|menu_pdf_|cfg_pedir_|cfg_confirmar_|tut_)",
        )
    )
    app.add_error_handler(tratar_erro_global)

    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
