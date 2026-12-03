"""
Suíte de testes automatizados do OrçaBot.

Valida todo o pipeline:
- Regras de negócio e desconto automático (5% a partir de R$ 1.500,00)
- CRUD do catálogo JSON e isolamento multi-usuário por telegram_user_id
- Geração de PDF A4 em memória RAM (BytesIO / sem gravar em disco)
- Persistência em SQLite com telegram_file_id e proteção contra acesso cruzado (IDOR)
- Resiliência de rede com fallback automático ViaCEP -> BrasilAPI
"""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import pymupdf as fitz
import requests

import api_client
import calculator
import database
import pdf_engine


class TestOrcaBotPipeline(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.temp_path = Path(self.temp_dir.name)
        self.db_path = self.temp_path / "test_orcamentos.db"
        self.catalogo = calculator.carregar_catalogo()

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def test_catalogo_carregado_e_parsing_de_itens(self) -> None:
        self.assertIsInstance(self.catalogo, list)

        catalogo_fixture = [
            {
                "codigo": "01",
                "ean": "7890001000011",
                "descricao": "CABO DE REDE UTP CAT6 305M",
                "un": "CX",
                "valor_unitario": 489.90,
            }
        ]

        item_cat, erro = calculator.interpretar_entrada_item("01 2", catalogo_fixture)
        self.assertIsNone(erro)
        self.assertIsNotNone(item_cat)
        self.assertEqual(item_cat["qtde"], 2.0)

        item_avulso, erro2 = calculator.interpretar_entrada_item("Suporte Rack 19; 3; PC; 85,50", catalogo_fixture)
        self.assertIsNone(erro2)
        self.assertEqual(item_avulso["un"], "PC")
        self.assertEqual(item_avulso["valor_unitario"], 85.50)

        item_invalido, erro3 = calculator.interpretar_entrada_item("99 1", catalogo_fixture)
        self.assertIsNone(item_invalido)
        self.assertIsNotNone(erro3)

    def test_regras_condicionais_desconto_progressivo(self) -> None:
        pct0, val0, _ = calculator.calcular_desconto_progressivo(600.00)
        self.assertEqual(pct0, 0.0)
        self.assertEqual(val0, 0.0)

        pct2, val2, _ = calculator.calcular_desconto_progressivo(2000.00)
        self.assertEqual(pct2, 5.0)
        self.assertEqual(val2, 100.0)

    def test_geracao_pdf_em_memoria_e_persistencia_sqlite(self) -> None:
        uid = 1001
        numero = database.obter_proximo_numero(user_id=uid, db_path=self.db_path)
        self.assertEqual(numero, "000000001")

        cliente = {
            "cliente_nome": "EMPRESA DEMO CLIENTE LTDA",
            "cliente_cpf": "11.222.333/0001-81",
            "cliente_end": "RUA DAS REDES, 404",
            "cliente_bairro": "CENTRO",
            "cliente_cep": "96015-000",
            "cliente_cidade": "PELOTAS/RS",
        }
        itens = [
            {"codigo": "7890001000011", "descricao": "CABO DE REDE UTP CAT6 305M", "qtde": 3, "un": "CX", "valor_unitario": 500.00},
            {"codigo": "7890001000035", "descricao": "SWITCH GIGABIT 8 PORTAS", "qtde": 1, "un": "UN", "valor_unitario": 200.00},
        ]

        orcamento = calculator.montar_orcamento(numero=numero, cliente=cliente, itens_brutos=itens)
        self.assertEqual(orcamento["desconto_pct"], 5.0)
        self.assertEqual(orcamento["valor_total_rs"], "1.615,00")

        # Gera PDF 100% em memória RAM sem gravar arquivo em disco
        pdf_bytes = pdf_engine.generate_pdf_bytes(orcamento)
        self.assertTrue(pdf_bytes.startswith(b"%PDF"))

        doc = fitz.open(stream=pdf_bytes, filetype="pdf")
        texto_pdf = doc[0].get_text("text")
        doc.close()

        self.assertIn("Comprovante de ORÇAMENTO", texto_pdf)
        self.assertIn("EMPRESA DEMO CLIENTE LTDA", texto_pdf)
        self.assertIn("1.700,00", texto_pdf)
        self.assertIn("85,00", texto_pdf)
        self.assertIn("1.615,00", texto_pdf)
        self.assertIn("Desconto", texto_pdf)

        database.salvar_orcamento(
            orcamento,
            telegram_user_id=uid,
            telegram_file_id="BQACAgEAAxkBAA_FAKE_FILE_ID",
            db_path=self.db_path,
        )
        ultimos = database.listar_ultimos(user_id=uid, limit=5, db_path=self.db_path)
        self.assertEqual(len(ultimos), 1)
        self.assertEqual(ultimos[0]["numero"], "000000001")
        self.assertEqual(ultimos[0]["telegram_file_id"], "BQACAgEAAxkBAA_FAKE_FILE_ID")

        buscado = database.buscar_por_numero("1", user_id=uid, db_path=self.db_path)
        self.assertIsNotNone(buscado)
        self.assertEqual(buscado["payload"]["cliente_nome"], "EMPRESA DEMO CLIENTE LTDA")
        self.assertEqual(database.obter_proximo_numero(user_id=uid, db_path=self.db_path), "000000002")

    def test_isolamento_multi_usuario(self) -> None:
        """Garante que dois usuários nunca enxergam histórico, empresa ou catálogo um do outro."""
        user_a = 111111
        user_b = 222222

        # Empresa isolada
        database.salvar_empresa({"empresa_nome": "EMPRESA DO USUARIO A"}, user_id=user_a, db_path=self.db_path)
        database.salvar_empresa({"empresa_nome": "EMPRESA DO USUARIO B"}, user_id=user_b, db_path=self.db_path)
        self.assertEqual(database.obter_empresa(user_id=user_a, db_path=self.db_path)["empresa_nome"], "EMPRESA DO USUARIO A")
        self.assertEqual(database.obter_empresa(user_id=user_b, db_path=self.db_path)["empresa_nome"], "EMPRESA DO USUARIO B")

        # Catálogo isolado
        database.salvar_catalogo_usuario(user_a, [{"codigo": "01", "descricao": "ITEM A", "un": "UN", "valor_unitario": 10.0}], db_path=self.db_path)
        database.salvar_catalogo_usuario(user_b, [], db_path=self.db_path)
        self.assertEqual(len(database.obter_catalogo_usuario(user_a, db_path=self.db_path)), 1)
        self.assertEqual(len(database.obter_catalogo_usuario(user_b, db_path=self.db_path)), 0)

        # Histórico isolado + proteção contra acesso cruzado (IDOR)
        orc_a = calculator.montar_orcamento(
            numero=database.obter_proximo_numero(user_id=user_a, db_path=self.db_path),
            cliente={"cliente_nome": "CLIENTE SECRETO A"},
            itens_brutos=[{"codigo": "01", "descricao": "ITEM A", "qtde": 1, "un": "UN", "valor_unitario": 100.0}],
        )
        database.salvar_orcamento(orc_a, telegram_user_id=user_a, telegram_file_id="FILE_A", db_path=self.db_path)

        # Usuário B não pode ver nem buscar o orçamento #1 do Usuário A, e sua própria numeração começa em #1
        self.assertEqual(database.contar_orcamentos(user_id=user_b, db_path=self.db_path), 0)
        self.assertIsNone(database.buscar_por_numero("1", user_id=user_b, db_path=self.db_path))
        self.assertEqual(database.obter_proximo_numero(user_id=user_b, db_path=self.db_path), "000000001")

        # Limpeza do Usuário B não afeta o Usuário A
        database.limpar_historico(user_id=user_b, db_path=self.db_path)
        self.assertEqual(database.contar_orcamentos(user_id=user_a, db_path=self.db_path), 1)

    def test_resiliencia_cep_fallback_para_brasilapi(self) -> None:
        """Simula timeout no ViaCEP e valida que a BrasilAPI assume automaticamente."""
        class MockBrasilAPIResponse:
            status_code = 200

            def json(self):
                return {
                    "cep": "01001000",
                    "street": "Praça da Sé",
                    "neighborhood": "Sé",
                    "city": "São Paulo",
                    "state": "SP",
                }

        def fake_get(url, *args, **kwargs):
            if "viacep.com.br" in url:
                raise requests.Timeout("Simulated ViaCEP timeout")
            return MockBrasilAPIResponse()

        with patch("api_client.requests.get", side_effect=fake_get):
            res = api_client.consultar_cep("01001000")

        self.assertTrue(res["ok"])
        self.assertEqual(res["origem_api"], "BrasilAPI (Fallback)")
        self.assertEqual(res["dados"]["cliente_cidade"], "São Paulo/SP")

    def test_validacao_documentos_invalidos(self) -> None:
        res_cep = api_client.consultar_cep("123")
        self.assertFalse(res_cep["ok"])

        res_cnpj = api_client.consultar_cnpj("12345")
        self.assertFalse(res_cnpj["ok"])

    def test_crud_catalogo_json(self) -> None:
        cat_tmp = self.temp_path / "catalogo_test.json"
        novo = calculator.adicionar_produto_catalogo("Fonte 12V 2A", 39.90, "UN", catalogo_path=cat_tmp)
        self.assertEqual(novo["codigo"], "01")
        self.assertEqual(novo["descricao"], "FONTE 12V 2A")

        editado = calculator.editar_produto_catalogo("01", "valor_unitario", 49.50, catalogo_path=cat_tmp)
        self.assertIsNotNone(editado)
        self.assertEqual(editado["valor_unitario"], 49.50)

        renomeado = calculator.editar_produto_catalogo("01", "codigo", "10", catalogo_path=cat_tmp)
        self.assertIsNotNone(renomeado)
        self.assertEqual(renomeado["codigo"], "10")

        ean_alt = calculator.editar_produto_catalogo("10", "ean", "7899999999999", catalogo_path=cat_tmp)
        self.assertEqual(ean_alt["ean"], "7899999999999")

        removido = calculator.excluir_produto_catalogo("10", catalogo_path=cat_tmp)
        self.assertIsNotNone(removido)
        self.assertEqual(calculator.carregar_catalogo(cat_tmp), [])

    def test_config_empresa_sqlite_e_pdf_sem_campos_falsos(self) -> None:
        uid = 3003
        empresa_salva = database.salvar_empresa(
            {
                "empresa_nome": "MINHA EMPRESA CHAT LTDA",
                "empresa_cnpj": "12.345.678/0001-90",
                "empresa_ie": "",
                "empresa_fone": "(53) 99999-0000",
                "empresa_end": "RUA DO CHAT, 10",
                "empresa_bairro": "CENTRO",
                "empresa_cidade": "PELOTAS/RS",
                "empresa_cep": "96015-000",
                "operador": "BRIAN",
                "pdv": "",
            },
            user_id=uid,
            db_path=self.db_path,
        )
        self.assertEqual(empresa_salva["empresa_nome"], "MINHA EMPRESA CHAT LTDA")
        self.assertEqual(database.obter_empresa(user_id=uid, db_path=self.db_path)["operador"], "BRIAN")

        orc = calculator.montar_orcamento(
            numero="000000009",
            cliente={"cliente_nome": "CLIENTE CHAT"},
            itens_brutos=[{"codigo": "01", "descricao": "ITEM TESTE", "qtde": 1, "un": "UN", "valor_unitario": 100.0}],
            empresa=empresa_salva,
        )
        pdf_bytes = pdf_engine.generate_pdf_bytes(orc)
        doc = fitz.open(stream=pdf_bytes, filetype="pdf")
        texto = doc[0].get_text("text")
        doc.close()

        self.assertIn("MINHA EMPRESA CHAT LTDA", texto)
        self.assertIn("Operador.: BRIAN", texto)
        self.assertNotIn("NETTECH", texto)
        self.assertNotIn("PDV:", texto)

    def test_limpeza_configuracoes(self) -> None:
        uid = 4004
        orc = calculator.montar_orcamento(
            numero="000000001",
            cliente={"cliente_nome": "TESTE LIMPEZA"},
            itens_brutos=[{"codigo": "01", "descricao": "ITEM", "qtde": 1, "un": "UN", "valor_unitario": 50.0}],
            empresa={"empresa_nome": "EMP TESTE"},
        )
        database.salvar_orcamento(orc, telegram_user_id=uid, telegram_file_id="FILE_1", db_path=self.db_path)
        database.salvar_empresa({"empresa_nome": "EMP TESTE"}, user_id=uid, db_path=self.db_path)

        self.assertEqual(database.contar_orcamentos(user_id=uid, db_path=self.db_path), 1)
        qtd_reg = database.limpar_historico(user_id=uid, db_path=self.db_path)
        self.assertEqual(qtd_reg, 1)
        self.assertEqual(database.contar_orcamentos(user_id=uid, db_path=self.db_path), 0)
        self.assertEqual(database.obter_proximo_numero(user_id=uid, db_path=self.db_path), "000000001")

        database.limpar_empresa(user_id=uid, db_path=self.db_path)
        self.assertEqual(database.obter_empresa(user_id=uid, db_path=self.db_path)["empresa_nome"], "")


if __name__ == "__main__":
    unittest.main()
