# OrçaBot — Automação de Orçamentos em PDF via Telegram e APIs

Projeto desenvolvido para a disciplina **Automação e Programabilidade em Redes** (UniSenac Campus Pelotas).

> **Teste o bot agora mesmo (online 24/7 no Railway):**
> - **Usuário no Telegram:** `@orcamentoredesbot`
> - **Acesso direto:** [https://t.me/orcamentoredesbot](https://t.me/orcamentoredesbot)

---

## Como Acessar e Usar o Bot (Sem Instalar Nada)

O **OrçaBot** está hospedado em nuvem e aberto em **modo multi-usuário isolado** (cada conta do Telegram possui sua própria empresa emissora, catálogo e histórico privados, sem interferir nos dados de outras pessoas):

1. Abra o **Telegram** (no celular, computador ou Telegram Web).
2. Acesse o link direto **[t.me/orcamentoredesbot](https://t.me/orcamentoredesbot)** ou pesquise por **`@orcamentoredesbot`** na barra de busca.
3. Toque em **Começar** (ou envie `/start`) para abrir o menu interativo.
4. Use **`/novo`** para emitir seu primeiro orçamento em PDF (ou **`/tutorial`** para ver o guia passo a passo).

### Comandos Disponíveis no Telegram

| Comando | Descrição |
| :--- | :--- |
| `/start` | Abre o menu principal interativo com resumo da conta |
| `/novo` | Inicia o fluxo guiado para criar um novo orçamento em PDF |
| `/empresa` | Cadastra ou edita os dados da empresa emissora (com busca por CNPJ/CEP) |
| `/catalogo` | Lista, cadastra, edita ou exclui produtos do seu catálogo |
| `/historico` | Exibe os últimos 5 orçamentos gerados pela sua conta |
| `/pdf <nº>` | Reenvia instantaneamente um PDF já gerado a partir da nuvem do Telegram (ex.: `/pdf 1`) |
| `/config` | Configurações e limpeza controlada (histórico, empresa, catálogo ou reset total) |
| `/status` | Diagnóstico de rede e latência (ms) das APIs externas e do banco de dados |
| `/tutorial` | Guia interativo passo a passo de uso do bot (também aceita `/ajuda`) |
| `/cancelar` | Cancela qualquer operação ou cadastro em andamento |

---

## 1. Sobre o Projeto e Problema Resolvido

### A Dor Real
Em rotinas comerciais e de prestação de serviços, emitir orçamentos em PDF costuma ser um processo manual, lento e sujeito a erros humanos: buscar dados cadastrais da empresa e do cliente (razão social, endereço, bairro, CEP), consultar tabelas de preços, calcular subtotais/descontos manualmente, montar o documento e enviar ao cliente.

### A Solução e o Ganho Prático
O **OrçaBot** automatiza todo esse fluxo diretamente pelo **Telegram**, com menu interativo e comandos `/`:
- **Preenchimento automático via APIs HTTPS:** ao informar um **CNPJ** (14 dígitos) ou **CEP** (8 dígitos), o bot consulta **BrasilAPI / ViaCEP / ReceitaWS** (com fallback automático de resiliência) para preencher cabeçalho da empresa e dados do cliente sem digitação manual.
- **Campos opcionais inteligentes:** permite complementar **CPF/CNPJ**, **Telefone**, **E-mail** e **Inscrição Estadual** em um toque quando ainda não estiverem preenchidos — e nenhuma informação de exemplo entra no PDF final.
- **CRUD completo do catálogo pelo Telegram:** cadastrar, editar (nº no catálogo, código/EAN, descrição, unidade e preço) e excluir itens direto pelo chat, inclusive durante um orçamento (com template inicial em `catalogo.json` e persistência individual por usuário no SQLite).
- **Regras de negócio e entrega instantânea:** aplica validação condicional (`if/else`) de **5% de desconto atacado a partir de R$ 1.500,00**, gera um **PDF A4 formatado** com PyMuPDF, entrega o arquivo direto no Telegram, registra o histórico no **SQLite** e pode notificar um **Webhook do Discord**.
- **Arquitetura multi-usuário com zero PDFs em disco:** qualquer usuário pode utilizar o bot no Telegram com **isolamento total por conta (`telegram_user_id`)** — empresa, catálogo e histórico são privados de cada usuário. Os PDFs são gerados **100% em memória RAM (`BytesIO`)** e armazenados na própria nuvem do Telegram via `file_id`, sem acumular arquivos no computador/servidor.
- **Configurações e limpeza controlada (`/config`):** permite zerar histórico, dados da empresa, catálogo ou fazer reset completo da própria conta com tela de confirmação.

---

## 2. Arquitetura e Fluxo de Funcionamento

O fluxo segue o modelo **Gatilho → Enriquecimento em Rede → Processamento Estruturado → Geração de Artefato → Saída/Auditoria**:

```mermaid
flowchart LR
    U["Usuário no Telegram<br/>(/start, /novo, /empresa, /catalogo, /status, /config)"] -->|HTTPS Long Polling| B["bot.py<br/>(Motor Python + Auth)"]
    B -->|CNPJ / CEP via HTTPS| API1["BrasilAPI / ViaCEP<br/>(JSON REST)"]
    API1 -.->|Fallback se timeout/429/5xx| API2["ReceitaWS / BrasilAPI<br/>(Resiliência)"]
    B <-->|CRUD JSON| CAT["catalogo.json"]
    B -->|Validação + if/else| CALC["calculator.py<br/>(Totais e Desconto 5%)"]
    CALC --> PDF["pdf_engine.py<br/>(PyMuPDF A4)"]
    PDF -->|Entrega do PDF + Resumo| U
    PDF -->|Persistência| DB["SQLite<br/>(data/orcamentos.db)"]
    B -.->|HTTPS POST Embed JSON| DISC["Discord Webhook<br/>(Auditoria Opcional)"]
```

### Estrutura de Arquivos
- `bot.py` — Orquestração do Bot do Telegram, menu interativo (`/start`), controle de acesso opcional (`ALLOWED_USER_IDS`), fluxo guiado (`/novo`), gestão da empresa (`/empresa`), CRUD do catálogo (`/catalogo`), limpeza de dados (`/config`), tutorial interativo (`/tutorial`), diagnóstico de rede (`/status`) e tratamento global de erros.
- `api_client.py` — Comunicação HTTPS com **BrasilAPI**, **ViaCEP** e **ReceitaWS** com fallback automático, health-check de latência (ms) e integração opcional com **Discord Webhook**.
- `calculator.py` — Leitura e persistência do `catalogo.json`, interpretação/validação de itens e regra condicional (`if/else`) de desconto automático (5% a partir de R$ 1.500,00).
- `pdf_engine.py` — Motor vetorial de geração do PDF A4 em memória RAM (`generate_pdf_bytes`) com PyMuPDF (`pymupdf`), tabela zebrada, quebra automática de linhas e fallback de fonte multiplataforma.
- `database.py` — Persistência multi-usuário em SQLite (isolada por `telegram_user_id`) para histórico, `telegram_file_id`, numeração sequencial, empresa emissora, catálogo individual e rotinas de limpeza.
- `config.py` — Carregamento seguro de credenciais e parâmetros via `.env`.
- `catalogo.json` — Catálogo inicial padrão (template JSON) carregado para novos usuários.
- `tests/test_pipeline.py` — Suíte com 9 testes automatizados cobrindo regras de cálculo, CRUD do catálogo, isolamento multi-usuário (proteção contra IDOR), limpeza de dados, resiliência de fallback e geração de PDF em memória.

---

## 3. Tecnologias e APIs Utilizadas

| Camada | Tecnologia / Serviço | Finalidade |
| :--- | :--- | :--- |
| **Linguagem** | Python 3.10+ (testado em 3.12) | Motor principal de automação |
| **Bot / Gatilho** | `python-telegram-bot` (Telegram Bot API) | Recebimento de comandos via HTTPS Long Polling, menus interativos e entrega do PDF |
| **APIs de CNPJ** | BrasilAPI (primária) + ReceitaWS (fallback) | Consulta automatizada de Razão Social e endereço via HTTPS/JSON com tolerância a falhas |
| **APIs de CEP** | ViaCEP (primária) + BrasilAPI v2 (fallback) | Preenchimento automático de endereço a partir do CEP via HTTPS/JSON |
| **Auditoria (Opcional)** | Discord Webhook API (HTTP POST JSON) | Notificação em tempo real de orçamentos emitidos (ativa quando configurada no `.env`) |
| **Geração de PDF** | PyMuPDF (`pymupdf`) | Renderização vetorial de PDF A4 com tabela zebrada e alinhamento preciso |
| **Dados Estruturados** | JSON (`catalogo.json`, payloads REST) + SQLite | Catálogo editável, empresa emissora, histórico e numeração sequencial |
| **Segurança** | `python-dotenv` (`.env`) | Isolamento de tokens, controle de acesso opcional (`ALLOWED_USER_IDS`) e isolamento multi-usuário por `telegram_user_id` |
| **Hospedagem (Deploy)** | Railway | Execução contínua em nuvem (24/7) sem depender de máquina local ligada |

---

## 4. Pré-requisitos e Como Executar

### Pré-requisitos
- **Python 3.10+** instalado
- Conta no **Telegram** e um token de bot criado no [@BotFather](https://t.me/BotFather)

### Passo a passo

1. **Clone o repositório:**
   ```bash
   git clone https://github.com/brnsg/orcabot-telegram-pdf.git
   cd orcabot-telegram-pdf
   ```

2. **Crie e ative o ambiente virtual:**
   ```powershell
   # Windows (PowerShell)
   python -m venv venv
   .\venv\Scripts\Activate.ps1
   ```
   ```bash
   # Linux / macOS
   python3 -m venv venv
   source venv/bin/activate
   ```

3. **Instale as dependências:**
   ```bash
   pip install -r requirements.txt
   ```

4. **Configure as variáveis de ambiente:**
   ```powershell
   # Windows (PowerShell)
   Copy-Item .env.example .env
   ```
   ```bash
   # Linux / macOS
   cp .env.example .env
   ```
   Edite o arquivo `.env` e preencha:
   - `TELEGRAM_BOT_TOKEN` (obtido no `@BotFather`) — **obrigatório**
   - *(Opcional)* `ALLOWED_USER_IDS` — deixe **vazio** para operar em modo público multi-usuário (cada conta tem empresa, catálogo e histórico 100% isolados pelo próprio `telegram_user_id`), ou informe IDs numéricos separados por vírgula para restringir o uso a contas específicas
   - *(Opcional)* `DISCORD_WEBHOOK_URL` para ativar o canal de auditoria no Discord

5. **Execute os testes automatizados (sem precisar de token do Telegram):**
   ```bash
   python -m unittest discover -s tests -v
   ```

6. **Inicie o bot:**
   ```bash
   python bot.py
   ```
   *(No Windows, você também pode iniciar com um duplo clique em `iniciar_bot.bat`. O bot permanece online enquanto o processo estiver em execução; para disponibilidade 24/7 sem depender do computador local, basta hospedar o serviço em uma nuvem/VPS com o mesmo `.env`.)*

---

## 5. Demonstração (Resultados)

### Diagnóstico de Rede e Latência em Tempo Real (`/status`)
![Diagnóstico das APIs no Telegram](docs/telegram_status.png)

### Fluxo Guiado de Emissão de Orçamento (`/novo`)
![Fluxo interativo /novo no Telegram](docs/telegram_novo.png)

### Comprovante de Orçamento Gerado Automaticamente em PDF A4
![Exemplo de PDF gerado pelo OrçaBot](docs/pdf_exemplo.png)

### Exemplo de Log de Execução
```text
2026-12-02 21:05:31 | INFO     | orcabot    | Banco de dados SQLite inicializado em: .../data/orcamentos.db
2026-12-02 21:05:31 | INFO     | orcabot    | Iniciando OrçaBot via Long Polling (Telegram Bot API)...
2026-12-02 21:05:32 | INFO     | orcabot    | Menu de comandos (/) registrado no Telegram.
2026-12-02 21:06:15 | INFO     | api_client | Consultando CEP 96015000 (primário: ViaCEP)
2026-12-02 21:06:42 | INFO     | orcabot    | Orçamento #000000001 gerado e entregue (total R$ 1.909,02).
```

---

## 6. Melhorias Futuras (Roadmap)

1. **Persistência Gerenciada em Nuvem (Volume / PostgreSQL) + Docker:** anexar Volume persistente no Railway (ou migrar a camada `database.py` para PostgreSQL gerenciado) e empacotar com `Dockerfile`, garantindo retenção permanente dos dados entre redeploys.
2. **Orquestração Híbrida com n8n + Webhook:** migrar o gatilho de *Long Polling* para *Webhook HTTPS* integrado a um fluxo n8n com envio automático do PDF também por e-mail ao cliente e sincronização com Google Sheets.
3. **Follow-up Automatizado (Agendamento Cron):** criar rotina agendada que identifica orçamentos emitidos há mais de 3 dias sem fechamento e dispara um lembrete no Telegram para acompanhamento comercial.
