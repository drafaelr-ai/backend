import unittest
from io import BytesIO

from flask import Flask
from flask_jwt_extended import create_access_token
from pypdf import PdfReader

from extensions import db, jwt
from models import Obra, Servico, User
from routes.cronograma_financeiro import cronograma_financeiro_bp


class CronogramaFinanceiroTest(unittest.TestCase):
    def setUp(self):
        app = Flask(__name__)
        app.config.update(
            SQLALCHEMY_DATABASE_URI='sqlite:///:memory:',
            JWT_SECRET_KEY='cronograma-financeiro-segredo-local',
            TESTING=True,
        )
        db.init_app(app)
        jwt.init_app(app)
        app.register_blueprint(cronograma_financeiro_bp)
        self.app = app
        self.client = app.test_client()
        with app.app_context():
            db.metadata.create_all(db.engine, tables=[
                db.metadata.tables[nome] for nome in (
                    'obra', 'servico', 'user', 'user_obra_association', 'cronograma_financeiro_servico',
                    'cronograma_financeiro_grupo', 'cronograma_financeiro_grupo_item',
                )
            ])
            obra = Obra(nome='Obra A')
            outra = Obra(nome='Obra B')
            usuario = User(username='planejador', password_hash='fixture', obras_permitidas=[obra])
            sem_modulo = User(
                username='sem_obras', password_hash='fixture',
                obras_permitidas=[obra], modulos_permitidos=['frota'],
            )
            db.session.add_all([obra, outra, usuario, sem_modulo])
            db.session.flush()
            servico = Servico(obra_id=obra.id, nome='Pintura', valor_global_mao_de_obra=600.12,
                              valor_global_material=400.03)
            externo = Servico(obra_id=outra.id, nome='Serviço externo')
            db.session.add_all([servico, externo])
            db.session.flush()
            self.rota = f'/obras/{obra.id}/cronograma-financeiro/semanal'
            self.obra_id = obra.id
            self.servico_id = servico.id
            self.externo_id = externo.id
            self.servico = f'{self.rota}/servicos/{servico.id}'
            self.servico_externo = f'{self.rota}/servicos/{externo.id}'
            self.outra_rota = f'/obras/{outra.id}/cronograma-financeiro/semanal'
            self.headers = self._autorizacao(usuario)
            self.headers_sem_modulo = self._autorizacao(sem_modulo)
            db.session.commit()

    @staticmethod
    def _autorizacao(usuario):
        return {'Authorization': f'Bearer {create_access_token(identity=str(usuario.id))}'}

    def test_leitura_salvamento_e_remocao(self):
        servicos = self.client.get(self.rota, headers=self.headers).get_json()['servicos']
        self.assertEqual(len(servicos), 1)
        self.assertEqual(servicos[0]['total_centavos'], 100015)
        self.assertIsNone(servicos[0]['previsao'])
        payload = {'semana_inicio': '2026-12-03', 'valor_semanal_centavos': 30000}
        for _ in range(2):
            response = self.client.put(self.servico, json=payload, headers=self.headers)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.get_json()['previsao']['semana_inicio'], '2026-12-03')
        payload['valor_semanal_centavos'] = 12000
        self.assertEqual(self.client.put(self.servico, json=payload, headers=self.headers).status_code, 200)
        servido = self.client.get(self.rota, headers=self.headers).get_json()['servicos'][0]
        self.assertEqual(servido['previsao']['semana_inicio'], '2026-12-03')
        self.assertEqual(servido['previsao']['valor_semanal_centavos'], 12000)
        self.assertEqual(servido['total_centavos'], 100015)
        resposta = self.client.delete(self.servico, headers=self.headers)
        self.assertEqual(resposta.status_code, 200)
        self.assertIsNone(resposta.get_json()['previsao'])
        self.assertEqual(self.client.delete(self.servico, headers=self.headers).status_code, 200)
        self.assertIsNone(self.client.get(self.rota, headers=self.headers).get_json()['servicos'][0]['previsao'])

    def test_isolamento_por_modulo_e_obra(self):
        self.assertEqual(self.client.get(self.rota).status_code, 401)
        self.assertEqual(self.client.get(self.rota, headers=self.headers_sem_modulo).status_code, 403)
        self.assertEqual(self.client.get(self.outra_rota, headers=self.headers).status_code, 403)
        payload = {'semana_inicio': '2026-12-03', 'valor_semanal_centavos': 30000}
        self.assertEqual(self.client.put(self.servico_externo, json=payload, headers=self.headers).status_code, 404)
        self.assertEqual(self.client.delete(self.servico_externo, headers=self.headers).status_code, 404)
        self.assertEqual(self.client.get(f'{self.rota}/pdf', headers=self.headers_sem_modulo).status_code, 403)
        self.assertEqual(self.client.get(f'{self.outra_rota}/pdf', headers=self.headers).status_code, 403)

    def test_valida_datas_e_valores(self):
        for valor in (True, 0, -1, 300.5, 100016):
            resposta = self.client.put(self.servico, headers=self.headers, json={
                'semana_inicio': '2026-12-03', 'valor_semanal_centavos': valor,
            })
            self.assertEqual(resposta.status_code, 400)
        for inicio in ('2026-02-30', '9999-12-31'):
            resposta = self.client.put(self.servico, headers=self.headers, json={
                'semana_inicio': inicio, 'valor_semanal_centavos': 30000,
            })
            self.assertEqual(resposta.status_code, 400)

    def test_grupo_isola_itens_e_preserva_previsao_individual(self):
        with self.app.app_context():
            material = Servico(obra_id=self.obra_id, nome='Materiais', valor_global_material=250)
            outro = Servico(obra_id=self.obra_id, nome='Outros materiais', valor_global_material=50)
            db.session.add_all([material, outro])
            db.session.flush()
            material_id, outro_id = material.id, outro.id
            db.session.commit()

        previsao = {'semana_inicio': '2026-12-03', 'valor_semanal_centavos': 40000}
        self.assertEqual(self.client.put(self.servico, json=previsao, headers=self.headers).status_code, 200)
        rota_grupos = f'{self.rota}/grupos'
        dados = {'nome': 'Pintura e materiais', 'servico_ids': [self.servico_id, material_id]}
        for ids in ([material_id, self.externo_id], [material_id, material_id]):
            self.assertEqual(self.client.post(rota_grupos, headers=self.headers,
                                             json={**dados, 'servico_ids': ids}).status_code, 400)
        criado = self.client.post(rota_grupos, json=dados, headers=self.headers)
        self.assertEqual(criado.status_code, 201)
        grupo = criado.get_json()
        self.assertEqual(grupo['total_centavos'], 125015)
        self.assertIsNone(grupo['previsao'])
        self.assertEqual(self.client.post(rota_grupos, json=dados, headers=self.headers).status_code, 409)

        rota_grupo = f'{rota_grupos}/{grupo["id"]}'
        novo = self.client.put(rota_grupo, headers=self.headers,
                               json={**dados, 'servico_ids': [self.servico_id, material_id, outro_id]})
        self.assertEqual(novo.status_code, 200)
        self.assertEqual(novo.get_json()['total_centavos'], 130015)
        salvo = self.client.put(f'{rota_grupo}/previsao', json=previsao, headers=self.headers)
        self.assertEqual(salvo.status_code, 200)
        self.assertEqual(salvo.get_json()['previsao']['semana_inicio'], '2026-12-03')
        self.assertEqual(self.client.put(self.servico, json=previsao, headers=self.headers).status_code, 409)
        atuais = self.client.get(self.rota, headers=self.headers).get_json()
        self.assertEqual(atuais['grupos'][0], salvo.get_json())
        self.assertEqual(next(s for s in atuais['servicos'] if s['id'] == self.servico_id)['previsao'],
                         salvo.get_json()['previsao'])
        pdf = self.client.get(f'{self.rota}/pdf?de=2026-12-03&ate=2026-12-03', headers=self.headers)
        texto = PdfReader(BytesIO(pdf.data)).pages[0].extract_text()
        self.assertIn('Pintura e materiais', texto)
        self.assertIn('Total previsto no período: R$ 400,00', texto)
        self.assertEqual(self.client.delete(rota_grupo, headers=self.headers).status_code, 204)
        atuais = self.client.get(self.rota, headers=self.headers).get_json()
        self.assertEqual(atuais['grupos'], [])
        self.assertTrue(next(s for s in atuais['servicos'] if s['id'] == self.servico_id)['previsao'])
        self.assertEqual(self.client.post(rota_grupos, json=dados, headers=self.headers).status_code, 201)

    def test_pdf_respeita_dias_e_conserva_a_numeracao_da_semana(self):
        dados = {'semana_inicio': '2026-12-03', 'valor_semanal_centavos': 30000}
        self.assertEqual(self.client.put(self.servico, json=dados, headers=self.headers).status_code, 200)
        rota = f'{self.rota}/pdf'
        self.assertEqual(self.client.get(f'{rota}?de=2026-12-17&ate=2026-12-10', headers=self.headers).status_code, 400)
        parcial = self.client.get(f'{rota}?de=2026-12-10&ate=2026-12-10', headers=self.headers)
        self.assertEqual(parcial.status_code, 200)
        self.assertEqual(parcial.mimetype, 'application/pdf')
        texto = PdfReader(BytesIO(parcial.data)).pages[0].extract_text()
        self.assertIn('Semana 2', texto)
        self.assertIn('Total previsto no período: R$ 300,00', texto)
        self.assertIn('10/12/2026', texto)
        self.assertNotIn('03/12/2026', texto)
        self.assertNotIn('17/12/2026', texto)
        sem_desembolso = self.client.get(f'{rota}?de=2026-12-07&ate=2026-12-09', headers=self.headers)
        self.assertIn('Sem desembolsos', PdfReader(BytesIO(sem_desembolso.data)).pages[0].extract_text())


if __name__ == '__main__':
    unittest.main()
