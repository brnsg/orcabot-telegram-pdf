"""
Camada de persistência em SQLite para histórico e numeração sequencial
dos orçamentos gerados pelo OrçaBot.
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
    """Cria as tabelas de orçamentos e configuração da empresa caso não existam."""
    with _get_connection(db_path) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS orcamentos (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                numero TEXT UNIQUE NOT NULL,
                emissao TEXT NOT NULL,
                cliente_nome TEXT NOT NULL,
                cliente_doc TEXT,
                valor_subtotal REAL NOT NULL,
                desconto_pct REAL NOT NULL,
                valor_desconto REAL NOT NULL,
                valor_total REAL NOT NULL,
                payload_json TEXT NOT NULL,
                pdf_path TEXT NOT NULL,
                telegram_user_id INTEGER
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS config_empresa (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                dados_json TEXT NOT NULL
            )
            """
        )
        conn.commit()


def obter_empresa(db_path: Path = config.DB_PATH) -> dict[str, str]:
    """
    Retorna os dados da empresa emissora configurados pelo chat no SQLite.
    Caso ainda não tenha sido configurada no chat, retorna o padrão de config.py.
    """
    init_db(db_path)
    with _get_connection(db_path) as conn:
        row = conn.execute("SELECT dados_json FROM config_empresa WHERE id = 1").fetchone()
    if row:
        dados = json.loads(row["dados_json"])
        if isinstance(dados, dict):
            return {k: str(dados.get(k, "")) for k in config.EMPRESA_CONFIG}
    return dict(config.EMPRESA_CONFIG)


def salvar_empresa(dados: dict[str, Any], db_path: Path = config.DB_PATH) -> dict[str, str]:
    """Salva os dados da empresa emissora informados pelo usuário no chat."""
    init_db(db_path)
    atual = obter_empresa(db_path)
    for chave in config.EMPRESA_CONFIG:
        if chave in dados:
            atual[chave] = str(dados[chave]).strip()

    with _get_connection(db_path) as conn:
        conn.execute(
            """
            INSERT INTO config_empresa (id, dados_json) VALUES (1, ?)
            ON CONFLICT(id) DO UPDATE SET dados_json = excluded.dados_json
            """,
            (json.dumps(atual, ensure_ascii=False),),
        )
    return atual


def limpar_empresa(db_path: Path = config.DB_PATH) -> None:
    """Remove os dados da empresa emissora salvos no SQLite."""
    init_db(db_path)
    with _get_connection(db_path) as conn:
        conn.execute("DELETE FROM config_empresa")


def contar_orcamentos(db_path: Path = config.DB_PATH) -> int:
    """Retorna a quantidade total de orçamentos salvos no histórico."""
    init_db(db_path)
    with _get_connection(db_path) as conn:
        row = conn.execute("SELECT COUNT(*) AS total FROM orcamentos").fetchone()
    return int(row["total"] or 0)


def limpar_historico(
    db_path: Path = config.DB_PATH,
    output_dir: Path = config.OUTPUT_DIR,
) -> tuple[int, int]:
    """
    Exclui todo o histórico de orçamentos (incluindo dados de clientes salvos neles),
    reinicia a numeração sequencial para 000000001 e remove os PDFs gerados em disco.

    Retorna: (registros_removidos, pdfs_removidos)
    """
    init_db(db_path)
    with _get_connection(db_path) as conn:
        row = conn.execute("SELECT COUNT(*) AS total FROM orcamentos").fetchone()
        qtd_registros = int(row["total"] or 0)
        conn.execute("DELETE FROM orcamentos")
        conn.execute("DELETE FROM sqlite_sequence WHERE name = 'orcamentos'")

    qtd_pdfs = 0
    if output_dir.exists():
        for pdf_file in output_dir.glob("*.pdf"):
            try:
                pdf_file.unlink()
                qtd_pdfs += 1
            except OSError:
                pass

    return qtd_registros, qtd_pdfs


def obter_proximo_numero(db_path: Path = config.DB_PATH) -> str:
    """Retorna o próximo número sequencial de orçamento formatado em 9 dígitos."""
    init_db(db_path)
    with _get_connection(db_path) as conn:
        row = conn.execute("SELECT MAX(id) AS max_id FROM orcamentos").fetchone()
        proximo_id = (row["max_id"] or 0) + 1
    return f"{proximo_id:09d}"


def salvar_orcamento(
    orcamento: dict[str, Any],
    pdf_path: str,
    telegram_user_id: Optional[int] = None,
    db_path: Path = config.DB_PATH,
) -> int:
    """Persiste um orçamento completo (incluindo o JSON estruturado) no SQLite."""
    init_db(db_path)
    with _get_connection(db_path) as conn:
        cursor = conn.execute(
            """
            INSERT INTO orcamentos (
                numero,
                emissao,
                cliente_nome,
                cliente_doc,
                valor_subtotal,
                desconto_pct,
                valor_desconto,
                valor_total,
                payload_json,
                pdf_path,
                telegram_user_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                orcamento["orcamento_num"],
                orcamento["emissao_data"],
                orcamento.get("cliente_nome") or "Consumidor",
                orcamento.get("cliente_cpf") or "",
                float(orcamento.get("subtotal_num", 0.0)),
                float(orcamento.get("desconto_pct", 0.0)),
                float(orcamento.get("desconto_num", 0.0)),
                float(orcamento.get("valor_total_num", 0.0)),
                json.dumps(orcamento, ensure_ascii=False),
                str(pdf_path),
                telegram_user_id,
            ),
        )
        conn.commit()
        return int(cursor.lastrowid)


def listar_ultimos(limit: int = 5, db_path: Path = config.DB_PATH) -> list[dict[str, Any]]:
    """Lista os últimos orçamentos emitidos em ordem decrescente."""
    init_db(db_path)
    with _get_connection(db_path) as conn:
        rows = conn.execute(
            """
            SELECT numero, emissao, cliente_nome, cliente_doc, valor_total, desconto_pct, pdf_path
            FROM orcamentos
            ORDER BY id DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
    return [dict(row) for row in rows]


def buscar_por_numero(numero: str, db_path: Path = config.DB_PATH) -> Optional[dict[str, Any]]:
    """Busca um orçamento pelo número (aceita '1' ou '000000001')."""
    init_db(db_path)
    digitos = "".join(ch for ch in str(numero) if ch.isdigit())
    if not digitos:
        return None
    numero_formatado = f"{int(digitos):09d}"

    with _get_connection(db_path) as conn:
        row = conn.execute(
            "SELECT * FROM orcamentos WHERE numero = ?",
            (numero_formatado,),
        ).fetchone()

    if not row:
        return None

    resultado = dict(row)
    resultado["payload"] = json.loads(resultado["payload_json"])
    return resultado
