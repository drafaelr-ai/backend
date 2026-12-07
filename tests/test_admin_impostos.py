import unittest

from flask import Flask
from flask_jwt_extended import create_access_token

from extensions_admin import db, jwt
from models_admin import Categoria, Imovel, Usuario
from models_admin.impostos import inferir_empresa
from routes_admin.lancamentos_admin import lancamentos_admin_bp


class ImpostosAdminTest(unittest.TestCase):
    def setUp(self):
        app = Flask(__name__)
        app.config.update(
            SQLALCHEMY_DATABASE_URI='sqlite:///:memory:',
            JWT_SECRET_KEY='fixture-admin-impostos-segredo-local',
            TESTING=True,
        )
        db.init_app(app)
        jwt.init_app(app)
        app.register_blueprint(lancamentos_admin_bp)
        self.client = app.test_client()
        self.contexto = app.app_context()
        self.contexto.push()
        self.addCleanup(self.contexto.pop)
        db.create_all()
        usuario = Usuario(username='gestor', nome='Gestor', role='admin', password_hash='teste')
        categoria = Categoria(nome='Outros', tipo='despesa')
        db.session.add_all([usuario, categoria])
        db.session.flush()
        impostos = Imovel(nome='IMPOSTOS', tipo='geral', usuario_id=usuario.id)
        outro = Imovel(nome='Condomínio', tipo='apartamento', usuario_id=usuario.id)
        db.session.add_all([impostos, outro])
        db.session.flush()
        self.outro_id = outro.id
        self.headers = {'Authorization': f'Bearer {create_access_token(identity=str(usuario.id))}'}
        self.dados = {
            'imovel_id': impostos.id, 'categoria_id': categoria.id, 'descricao': 'Guia GPS', 'valor': 125.30,
            'data_lancamento': '2026-12-07',
        }
        db.session.commit()

    def test_classifica_descricoes_sem_adivinhar_ambiguidades(self):
        self.assertEqual(inferir_empresa('GPS - BAYMA FILHO CONSTRUTORA'), 'construtora')
        self.assertEqual(inferir_empresa('IRPF HOLDING'), 'holding')
        self.assertEqual(inferir_empresa('GPS BOA-ESTADIA PLATAFORMA DIGITAL LTDA'), 'boa_estadia')
        self.assertIsNone(inferir_empresa('Guia de imposto'))
        self.assertIsNone(inferir_empresa('Cotas Holding / Boa Estadia'))

    def test_exige_empresa_no_imposto_e_herda_nas_recorrencias(self):
        invalido = self.client.post('/lancamentos', json=self.dados, headers=self.headers)
        self.assertEqual(invalido.status_code, 400)
        invalido = self.client.post('/lancamentos', json={**self.dados, 'empresa_imposto': 'outra'}, headers=self.headers)
        self.assertEqual(invalido.status_code, 400)

        dados = {**self.dados, 'empresa_imposto': 'holding', 'recorrente': True, 'qtd_parcelas': 2}
        criado = self.client.post('/lancamentos', json=dados, headers=self.headers)
        self.assertEqual(criado.status_code, 201)
        itens = criado.get_json()['lancamentos']
        self.assertEqual([l['empresa_imposto'] for l in itens], ['holding', 'holding'])

        rota = f"/lancamentos/{itens[0]['id']}"
        editado = self.client.put(rota, json={'empresa_imposto': 'boa_estadia'}, headers=self.headers)
        self.assertEqual(editado.get_json()['empresa_imposto'], 'boa_estadia')
        self.assertEqual(editado.get_json()['valor'], 125.30)
        self.assertEqual(editado.get_json()['data_lancamento'], '2026-12-07')
        self.assertEqual(self.client.put(rota, json={'empresa_imposto': ''}, headers=self.headers).status_code, 400)

        consulta = self.client.get('/lancamentos', headers=self.headers).get_json()
        self.assertEqual({l['empresa_imposto'] for l in consulta}, {'boa_estadia', 'holding'})

    def test_conta_comum_continua_aceitando_lancamento_sem_empresa(self):
        criado = self.client.post('/lancamentos', json={**self.dados, 'imovel_id': self.outro_id}, headers=self.headers)
        self.assertEqual(criado.status_code, 201)
        self.assertIsNone(criado.get_json()['empresa_imposto'])
        self.assertFalse(criado.get_json()['eh_imposto'])
