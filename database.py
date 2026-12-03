"""
Camada de persistência multi-usuário em SQLite com isolamento por telegram_user_id.

Características:
- Isolamento total por conta: cada usuário enxerga e gerencia apenas seus próprios
  orçamentos, dados da empresa emissora e catálogo de produtos.
- Armazenamento enxuto: guarda apenas metadados/JSON leves e o `telegram_file_id`
  do PDF hospedado na nuvem do próprio Telegram (zero arquivos PDF salvos em disco).
"""

from contextlib import contextmanager
import json
import sqlite3
from pathlib import Path
from typing import Any, Iterator, Optional

import config


@contextmanager
def _get_connection(db_path: Path = config.DB_PATH) -> Iterator[sqlite3.Connection]:
    """Abre conexão SQLite com fechamento garantido ao sair do bloco."""
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db(db_path: Path = config.DB_PATH) -> None:
    """Cria/migra as tabelas multi-usuário no SQLite."""
    with _get_connection(db_path) as conn:
        # Migração segura: se existir tabela antiga sem coluna telegram_file_id, recria limpa
        cols_row = conn.execute("PRAGMA table_info(orcamentos)").fetchall()
        col_names = {r["name"] for r in cols_row}
        if col_names and "telegram_file_id" not in col_names:
            conn.execute("DROP TABLE orcamentos")

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS orcamentos (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                telegram_user_id INTEGER NOT NULL,
                numero TEXT NOT NULL,
                emissao TEXT NOT NULL,
                cliente_nome TEXT NOT NULL,
                cliente_doc TEXT,
                valor_subtotal REAL NOT NULL,
                desconto_pct REAL NOT NULL,
                valor_desconto REAL NOT NULL,
                valor_total REAL NOT NULL,
                payload_json TEXT NOT NULL,
                telegram_file_id TEXT DEFAULT '',
                UNIQUE(telegram_user_id, numero)
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS config_empresa_usuarios (
                telegram_user_id INTEGER PRIMARY KEY,
                dados_json TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS catalogos_usuarios (
                telegram_user_id INTEGER PRIMARY KEY,
                itens_json TEXT NOT NULL
            )
            """
        )


# ==============================================================================
# Empresa Emissora (isolada por usuário)
# ==============================================================================


def obter_empresa(user_id: int = 0, db_path: Path = config.DB_PATH) -> dict[str, str]:
    """Retorna os dados da empresa emissora salvos para este usuário."""
    init_db(db_path)
    with _get_connection(db_path) as conn:
        row = conn.execute(
            "SELECT dados_json FROM config_empresa_usuarios WHERE telegram_user_id = ?",
            (int(user_id),),
        ).fetchone()
    if row:
        dados = json.loads(row["dados_json"])
        if isinstance(dados, dict):
            return {k: str(dados.get(k, "")) for k in config.EMPRESA_CONFIG}
    return dict(config.EMPRESA_CONFIG)


def salvar_empresa(
    dados: dict[str, Any],
    user_id: int = 0,
    db_path: Path = config.DB_PATH,
) -> dict[str, str]:
    """Salva os dados da empresa emissora exclusivamente para este usuário."""
    init_db(db_path)
    atual = obter_empresa(user_id=user_id, db_path=db_path)
    for chave in config.EMPRESA_CONFIG:
        if chave in dados:
            atual[chave] = str(dados[chave]).strip()

    with _get_connection(db_path) as conn:
        conn.execute(
            """
            INSERT INTO config_empresa_usuarios (telegram_user_id, dados_json)
            VALUES (?, ?)
            ON CONFLICT(telegram_user_id) DO UPDATE SET dados_json = excluded.dados_json
            """,
            (int(user_id), json.dumps(atual, ensure_ascii=False)),
        )
    return atual


def limpar_empresa(user_id: int = 0, db_path: Path = config.DB_PATH) -> None:
    """Remove os dados da empresa emissora salvos para este usuário."""
    init_db(db_path)
    with _get_connection(db_path) as conn:
        conn.execute(
            "DELETE FROM config_empresa_usuarios WHERE telegram_user_id = ?",
            (int(user_id),),
        )


# ==============================================================================
# Catálogo de Produtos (isolado por usuário, com seed inicial do catalogo.json)
# ==============================================================================


def obter_catalogo_usuario(
    user_id: int,
    catalogo_padrao_path: Path = config.CATALOGO_PATH,
    db_path: Path = config.DB_PATH,
) -> list[dict[str, Any]]:
    """
    Retorna o catálogo privado deste usuário.
    Na primeira vez, carrega os itens iniciais do arquivo catalogo.json.
    """
    init_db(db_path)
    with _get_connection(db_path) as conn:
        row = conn.execute(
            "SELECT itens_json FROM catalogos_usuarios WHERE telegram_user_id = ?",
            (int(user_id),),
        ).fetchone()
    if row:
        dados = json.loads(row["itens_json"])
        return dados if isinstance(dados, list) else []

    if catalogo_padrao_path.exists():
        with open(catalogo_padrao_path, "r", encoding="utf-8") as f:
            padrao = json.load(f)
        return padrao if isinstance(padrao, list) else []
    return []


def salvar_catalogo_usuario(
    user_id: int,
    itens: list[dict[str, Any]],
    db_path: Path = config.DB_PATH,
) -> None:
    """Persiste o catálogo privado deste usuário no SQLite."""
    init_db(db_path)
    with _get_connection(db_path) as conn:
        conn.execute(
            """
            INSERT INTO catalogos_usuarios (telegram_user_id, itens_json)
            VALUES (?, ?)
            ON CONFLICT(telegram_user_id) DO UPDATE SET itens_json = excluded.itens_json
            """,
            (int(user_id), json.dumps(itens, ensure_ascii=False)),
        )


# ==============================================================================
# Orçamentos e Histórico (isolado por usuário + file_id na nuvem do Telegram)
# ==============================================================================


def obter_proximo_numero(user_id: int = 0, db_path: Path = config.DB_PATH) -> str:
    """Retorna o próximo número sequencial de orçamento (9 dígitos) para este usuário."""
    init_db(db_path)
    with _get_connection(db_path) as conn:
        row = conn.execute(
            "SELECT MAX(CAST(numero AS INTEGER)) AS max_num FROM orcamentos WHERE telegram_user_id = ?",
            (int(user_id),),
        ).fetchone()
        proximo = (row["max_num"] or 0) + 1
    return f"{proximo:09d}"


def salvar_orcamento(
    orcamento: dict[str, Any],
    telegram_user_id: int = 0,
    telegram_file_id: str = "",
    db_path: Path = config.DB_PATH,
) -> int:
    """Persiste um orçamento isolado por usuário com o file_id na nuvem do Telegram."""
    init_db(db_path)
    with _get_connection(db_path) as conn:
        cursor = conn.execute(
            """
            INSERT INTO orcamentos (
                telegram_user_id,
                numero,
                emissao,
                cliente_nome,
                cliente_doc,
                valor_subtotal,
                desconto_pct,
                valor_desconto,
                valor_total,
                payload_json,
                telegram_file_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                int(telegram_user_id),
                orcamento["orcamento_num"],
                orcamento["emissao_data"],
                orcamento.get("cliente_nome") or "Não informado",
                orcamento.get("cliente_cpf") or "",
                float(orcamento.get("subtotal_num", 0.0)),
                float(orcamento.get("desconto_pct", 0.0)),
                float(orcamento.get("desconto_num", 0.0)),
                float(orcamento.get("valor_total_num", 0.0)),
                json.dumps(orcamento, ensure_ascii=False),
                str(telegram_file_id or ""),
            ),
        )
        return int(cursor.lastrowid)


def listar_ultimos(
    user_id: int = 0,
    limit: int = 5,
    db_path: Path = config.DB_PATH,
) -> list[dict[str, Any]]:
    """Lista os últimos orçamentos emitidos exclusivamente por este usuário."""
    init_db(db_path)
    with _get_connection(db_path) as conn:
        rows = conn.execute(
            """
            SELECT numero, emissao, cliente_nome, cliente_doc, valor_total, desconto_pct, telegram_file_id
            FROM orcamentos
            WHERE telegram_user_id = ?
            ORDER BY id DESC
            LIMIT ?
            """,
            (int(user_id), limit),
        ).fetchall()
    return [dict(row) for row in rows]


def buscar_por_numero(
    numero: str,
    user_id: int = 0,
    db_path: Path = config.DB_PATH,
) -> Optional[dict[str, Any]]:
    """Busca um orçamento pelo número restringindo estritamente ao dono (telegram_user_id)."""
    init_db(db_path)
    digitos = "".join(ch for ch in str(numero) if ch.isdigit())
    if not digitos:
        return None
    numero_formatado = f"{int(digitos):09d}"

    with _get_connection(db_path) as conn:
        row = conn.execute(
            "SELECT * FROM orcamentos WHERE telegram_user_id = ? AND numero = ?",
            (int(user_id), numero_formatado),
        ).fetchone()

    if not row:
        return None

    resultado = dict(row)
    resultado["payload"] = json.loads(resultado["payload_json"])
    return resultado


def contar_orcamentos(user_id: int = 0, db_path: Path = config.DB_PATH) -> int:
    """Retorna a quantidade de orçamentos salvos para este usuário."""
    init_db(db_path)
    with _get_connection(db_path) as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS total FROM orcamentos WHERE telegram_user_id = ?",
            (int(user_id),),
        ).fetchone()
    return int(row["total"] or 0)


def limpar_historico(user_id: int = 0, db_path: Path = config.DB_PATH) -> int:
    """
    Exclui todo o histórico de orçamentos exclusivamente deste usuário,
    reiniciando sua numeração sequencial para #000000001.
    """
    init_db(db_path)
    with _get_connection(db_path) as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS total FROM orcamentos WHERE telegram_user_id = ?",
            (int(user_id),),
        ).fetchone()
        qtd_registros = int(row["total"] or 0)
        conn.execute(
            "DELETE FROM orcamentos WHERE telegram_user_id = ?",
            (int(user_id),),
        )
    return qtd_registros
