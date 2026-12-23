# Testes das respostas de erro HTTP (404, 403, 500, 429, 503 e outras sem corpo ou vindas de proxy).
# Rodar na raiz do projeto: .venv\Scripts\python -m unittest testes.test_erros_http
#
# Diferente dos outros testes, este importa o app. Por isso:
#   - o mysql.connector.connect é bloqueado ANTES do import (nenhum teste toca o banco real);
#   - as rotas que consultam o banco recebem um banco simulado em hooks.get_db_connection;
#   - rotas de teste são registradas só para provocar os erros que o app não gera sozinho.
# Sem as dependências do projeto instaladas (ex.: no CI, que só roda regras puras), os testes são pulados.

import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

os.environ.setdefault("OPENAI_API_KEY", "chave-falsa-de-teste")
os.environ.setdefault("SECRET_KEY", "segredo-de-teste")

try:
    import mysql.connector

    def _banco_bloqueado(*args, **kwargs):
        raise AssertionError("O teste tentou abrir uma conexão MySQL real.")

    mysql.connector.connect = _banco_bloqueado

    from flask import abort

    from app import app
    from config import TERMOS_VERSAO
    from extensoes import limiter
    from servicos.sessao import impressao_senha

    DEPENDENCIAS_OK = True
except ImportError:
    DEPENDENCIAS_OK = False

HASH_SENHA = "hash-de-teste"


class CursorFalso:
    def __init__(self, usuario):
        self.usuario = usuario

    def execute(self, *args, **kwargs):
        pass

    def fetchone(self):
        return self.usuario

    def close(self):
        pass


class ConexaoFalsa:
    def __init__(self, usuario):
        self.usuario = usuario

    def cursor(self, *args, **kwargs):
        return CursorFalso(self.usuario)

    def close(self):
        pass


def usuario_ativo():
    return {
        "status": "ativo",
        "senha_hash": HASH_SENHA,
        "termos_versao": TERMOS_VERSAO,
        "consentimento_saude_versao": TERMOS_VERSAO,
    }


def _erro_500():
    raise RuntimeError("falha inesperada com detalhe interno secreto")


def _resposta_204():
    return "", 204


def _limitada():
    return "ok"


@unittest.skipUnless(DEPENDENCIAS_OK, "dependências do projeto não instaladas")
class TestErrosHttp(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        app.config.update(TESTING=False, PROPAGATE_EXCEPTIONS=False, WTF_CSRF_ENABLED=False)

        # Rotas só de teste: o app não gera 500, 502, 504 nem 204 sozinho
        app.add_url_rule("/_teste/500", "teste_500", _erro_500)
        app.add_url_rule("/_teste/204", "teste_204", _resposta_204)
        app.add_url_rule("/_teste/limitada", "teste_limitada", limiter.limit("2 per minute")(_limitada))

        for codigo in (502, 503, 504):
            app.add_url_rule(
                f"/_teste/{codigo}", f"teste_{codigo}", lambda c=codigo: abort(c)
            )

    def setUp(self):
        limiter.reset()
        self.cliente = app.test_client()

    def logar_como(self, tipo):
        with self.cliente.session_transaction() as sessao:
            sessao["usuario_id"] = 1
            sessao["tipo_usuario"] = tipo
            sessao["senha_v"] = impressao_senha(HASH_SENHA)

    # --- 404 ---------------------------------------------------------------

    def test_404_rota_inexistente(self):
        resposta = self.cliente.get("/essa-rota-nao-existe")
        self.assertEqual(resposta.status_code, 404)

    def test_404_nome_de_arquivo_suspeito_nao_consulta_o_banco(self):
        # secure_filename muda o nome, então a rota recusa antes de abrir o banco
        resposta = self.cliente.get("/uploads/foto com espaco.png")
        self.assertEqual(resposta.status_code, 404)

    def test_404_nao_vaza_detalhes_internos(self):
        corpo = self.cliente.get("/essa-rota-nao-existe").get_data(as_text=True)
        self.assertNotIn("Traceback", corpo)
        self.assertNotIn(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), corpo)

    # --- 403 ---------------------------------------------------------------

    def test_403_perfil_errado_na_rota_de_usuario_comum(self):
        with mock.patch("hooks.get_db_connection", return_value=ConexaoFalsa(usuario_ativo())):
            self.logar_como("admin")
            resposta = self.cliente.get("/meu-perfil/editar")
        self.assertEqual(resposta.status_code, 403)

    def test_sem_login_redireciona_em_vez_de_403(self):
        resposta = self.cliente.get("/meu-perfil/editar")
        self.assertEqual(resposta.status_code, 302)
        self.assertIn("/login", resposta.headers["Location"])

    # --- 500 ---------------------------------------------------------------

    def test_500_erro_inesperado(self):
        resposta = self.cliente.get("/_teste/500")
        self.assertEqual(resposta.status_code, 500)

    def test_500_nao_mostra_a_mensagem_da_excecao(self):
        corpo = self.cliente.get("/_teste/500").get_data(as_text=True)
        self.assertNotIn("detalhe interno secreto", corpo)
        self.assertNotIn("Traceback", corpo)

    # --- 429 ---------------------------------------------------------------

    def test_429_depois_do_limite_de_requisicoes(self):
        self.assertEqual(self.cliente.get("/_teste/limitada").status_code, 200)
        self.assertEqual(self.cliente.get("/_teste/limitada").status_code, 200)
        self.assertEqual(self.cliente.get("/_teste/limitada").status_code, 429)

    def test_429_html_mostra_a_pagina_amigavel(self):
        for _ in range(2):
            self.cliente.get("/_teste/limitada")
        resposta = self.cliente.get("/_teste/limitada", headers={"Accept": "text/html"})
        self.assertEqual(resposta.status_code, 429)
        self.assertIn("Muitas tentativas", resposta.get_data(as_text=True))

    def test_429_json_para_chamadas_de_fetch(self):
        for _ in range(2):
            self.cliente.get("/_teste/limitada")
        resposta = self.cliente.get("/_teste/limitada", headers={"Accept": "application/json"})
        self.assertEqual(resposta.status_code, 429)
        self.assertIn("erro", resposta.get_json())

    # --- 503 ---------------------------------------------------------------

    def test_503_banco_fora_do_ar_nao_libera_quem_esta_logado(self):
        # Sem como confirmar o status da conta, o app nega o acesso em vez de liberar
        self.logar_como("usuario")
        resposta = self.cliente.get("/meu-perfil/editar")
        self.assertEqual(resposta.status_code, 503)

    def test_503_nao_afeta_quem_nao_esta_logado(self):
        resposta = self.cliente.get("/essa-rota-nao-existe")
        self.assertEqual(resposta.status_code, 404)

    # --- 204, 502 e 504 ----------------------------------------------------
    # O app não devolve esses códigos em nenhuma rota. 502 e 504 vêm do proxy ou do gunicorn
    # (--timeout 60), fora do Flask. Aqui só se garante o que o app controla: a resposta
    # chega sem corpo ou com o corpo padrão e continua recebendo os cabeçalhos de segurança.

    def test_204_resposta_sem_corpo(self):
        resposta = self.cliente.get("/_teste/204")
        self.assertEqual(resposta.status_code, 204)
        self.assertEqual(resposta.get_data(), b"")

    def test_502_503_504_status_corretos(self):
        for codigo in (502, 503, 504):
            with self.subTest(codigo=codigo):
                resposta = self.cliente.get(f"/_teste/{codigo}")
                self.assertEqual(resposta.status_code, codigo)

    # --- Cabeçalhos de segurança em respostas de erro -----------------------

    def test_respostas_de_erro_levam_cabecalhos_de_seguranca(self):
        rotas = {
            404: "/essa-rota-nao-existe",
            500: "/_teste/500",
            502: "/_teste/502",
            503: "/_teste/503",
            504: "/_teste/504",
            204: "/_teste/204",
        }
        for codigo, caminho in rotas.items():
            with self.subTest(codigo=codigo):
                resposta = self.cliente.get(caminho)
                self.assertEqual(resposta.status_code, codigo)
                self.assertIn("Content-Security-Policy", resposta.headers)
                self.assertEqual(resposta.headers.get("X-Content-Type-Options"), "nosniff")
                self.assertEqual(resposta.headers.get("X-Frame-Options"), "DENY")


if __name__ == "__main__":
    unittest.main()
