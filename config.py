"""
Módulo de configuração central do OrçaBot.

Carrega credenciais, parâmetros de rede, dados da empresa emissora e regras
de negócio exclusivamente a partir de variáveis de ambiente (.env), evitando
qualquer exposição de dados sensíveis no código-fonte.
"""

import os
from pathlib import Path
from dotenv import load_dotenv

# Diretórios base do projeto
BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
OUTPUT_DIR = BASE_DIR / "output"
LOGS_DIR = BASE_DIR / "logs"

# Garante que as pastas locais existam em tempo de execução
for _directory in (DATA_DIR, OUTPUT_DIR, LOGS_DIR):
    _directory.mkdir(parents=True, exist_ok=True)

# Carrega o arquivo .env localizado na raiz do projeto (se existir)
load_dotenv(BASE_DIR / ".env")

# Caminhos de arquivos
DB_PATH = DATA_DIR / "orcamentos.db"
CATALOGO_PATH = BASE_DIR / "catalogo.json"
LOG_FILE_PATH = LOGS_DIR / "orcabot.log"

# Credenciais e segurança do Telegram
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()


def _parse_allowed_ids(raw_value: str) -> set[int]:
    """Converte a variável ALLOWED_USER_IDS (CSV) em um conjunto de inteiros."""
    ids: set[int] = set()
    for part in raw_value.split(","):
        cleaned = part.strip()
        if cleaned.isdigit():
            ids.add(int(cleaned))
    return ids


ALLOWED_USER_IDS = _parse_allowed_ids(os.getenv("ALLOWED_USER_IDS", ""))

# Integração opcional com Discord Webhook
DISCORD_WEBHOOK_URL = os.getenv("DISCORD_WEBHOOK_URL", "").strip()

# Resiliência de rede (timeout padrão em segundos para APIs externas)
API_TIMEOUT_SECONDS = float(os.getenv("API_TIMEOUT_SECONDS", "8"))

# Dados da empresa emissora (por padrão vazios — informados diretamente no chat do Telegram)
EMPRESA_CONFIG = {
    "empresa_nome": os.getenv("EMPRESA_NOME", "").strip(),
    "empresa_fone": os.getenv("EMPRESA_FONE", "").strip(),
    "empresa_cnpj": os.getenv("EMPRESA_CNPJ", "").strip(),
    "empresa_ie": os.getenv("EMPRESA_IE", "").strip(),
    "empresa_end": os.getenv("EMPRESA_END", "").strip(),
    "empresa_bairro": os.getenv("EMPRESA_BAIRRO", "").strip(),
    "empresa_cidade": os.getenv("EMPRESA_CIDADE", "").strip(),
    "empresa_cep": os.getenv("EMPRESA_CEP", "").strip(),
    "operador": os.getenv("EMPRESA_OPERADOR", "").strip(),
    "pdv": os.getenv("EMPRESA_PDV", "").strip(),
}

# Regra condicional de desconto automático (atacado)
DESCONTO_ATACADO_MIN = float(os.getenv("DESCONTO_ATACADO_MIN", "1500.00"))
DESCONTO_ATACADO_PCT = float(os.getenv("DESCONTO_ATACADO_PCT", "5.0"))
