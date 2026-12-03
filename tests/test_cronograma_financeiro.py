import unittest
from datetime import date
from io import BytesIO

from flask import Flask
from flask_jwt_extended import create_access_token
from pypdf import PdfReader

from extensions import db, jwt
from models import (
    Boleto, Lancamento, Obra, OrcamentoEngEtapa, OrcamentoEngItem, PagamentoFuturo,
    PagamentoParcelado, PagamentoServico, ParcelaIndividual, Servico, User,
)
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
                    'cronograma_financeiro_titulo', 'cronograma_financeiro_desembolso', 'lancamento', 'boleto', 'pagamento_futuro',
                    'pagamento_parcelado_v2', 'parcela_individual',
                    'pagamento_servico', 'orcamento_eng_etapa', 'orcamento_eng_item',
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
            self.outra_obra_id = outra.id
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
        rota_desembolsos = f'{self.rota}/desembolsos'
        desembolso = {'tipo': 'servico', 'data': '2026-12-03', 'valor_centavos': 10000}
        externo = self.client.post(rota_desembolsos, headers=self.headers,
                                  json={**desembolso, 'item_id': self.externo_id})
        self.assertEqual(externo.status_code, 404)
        criado = self.client.post(rota_desembolsos, headers=self.headers,
                                 json={**desembolso, 'item_id': self.servico_id})
        identificador = criado.get_json()['servicos'][0]['desembolsos'][0]['id']
        self.assertEqual(self.client.delete(f'{rota_desembolsos}/{identificador}',
                                            headers=self.headers_sem_modulo).status_code, 403)
        self.assertEqual(self.client.delete(f'{self.outra_rota}/desembolsos/{identificador}',
                                            headers=self.headers).status_code, 403)

    def test_planejamento_dos_lancamentos_em_aberto(self):
        rota = '/previsao-financeira/lancamentos'
        vencimento = date(2026, 12, 3)
        with self.app.app_context():
            conta = Lancamento(obra_id=self.obra_id, tipo='Material', descricao='Compra parcial',
                               valor_total=150.15, valor_pago=50.10, data=vencimento, data_vencimento=vencimento)
            sem_data = Lancamento(obra_id=self.obra_id, tipo='Material', descricao='Conta sem vencimento',
                                  valor_total=20, data=vencimento)
            boleto = Boleto(obra_id=self.obra_id, descricao='Aluguel', valor=220,
                            data_vencimento=vencimento, status='Vencido', codigo_barras='1' * 44)
            duplicado = PagamentoFuturo(obra_id=self.obra_id, descricao='Boleto importado de novo',
                                        valor=220, data_vencimento=vencimento, codigo_barras='1' * 44)
            futuro = PagamentoFuturo(obra_id=self.obra_id, descricao='Frete', valor=30, data_vencimento=vencimento)
            pago = PagamentoFuturo(obra_id=self.obra_id, descricao='Compra baixada',
                                   valor=80, data_vencimento=vencimento, status='Pago')
            servico_a_pagar = PagamentoServico(servico_id=self.servico_id, data=vencimento,
                                               data_vencimento=vencimento, tipo_pagamento='material',
                                               valor_total=120, valor_pago=20, status='A Pagar')
            externo = PagamentoFuturo(obra_id=self.outra_obra_id, descricao='Conta de outra obra',
                                      valor=99, data_vencimento=vencimento)
            parcelado = PagamentoParcelado(obra_id=self.obra_id, descricao='Equipamento', numero_parcelas=2,
                                            valor_total=200, valor_parcela=100, data_primeira_parcela=vencimento)
            db.session.add_all([conta, sem_data, boleto, duplicado, futuro, pago, externo, parcelado, servico_a_pagar])
            db.session.flush()
            db.session.add(ParcelaIndividual(pagamento_parcelado_id=parcelado.id, numero_parcela=1,
                                            valor_parcela=100, data_vencimento=vencimento, status='Pendente'))
            conta_id, sem_data_id, externo_id = conta.id, sem_data.id, externo.id
            db.session.commit()

        self.assertEqual(self.client.get(rota).status_code, 401)
        self.assertEqual(self.client.get(rota, headers=self.headers_sem_modulo).status_code, 403)
        self.assertEqual(self.client.get(f'{rota}?obra_id={self.outra_obra_id}', headers=self.headers).status_code, 403)
        itens = self.client.get(rota, headers=self.headers).get_json()['lancamentos']
        self.assertEqual({item['nome'] for item in itens},
                         {'Compra parcial', 'Aluguel', 'Frete', 'Equipamento · Parcela 1/2', 'Conta sem vencimento', 'Pintura'})
        self.assertEqual(next(item['total_centavos'] for item in itens if item['tipo'] == 'pagamento_servico'), 10000)
        id_conta = f'lancamento:{conta_id}'
        id_sem_data = f'lancamento:{sem_data_id}'
        self.assertEqual(next(item['total_centavos'] for item in itens if item['id'] == id_conta), 10005)
        selecao = {'id': id_conta, 'incluido': True, 'data_prevista': '2026-12-09'}
        for invalido, status in [
            ({'id': id_sem_data, 'incluido': True}, 400),
            ({'id': f'pagamento_futuro:{externo_id}', 'incluido': True}, 409),
        ]:
            resposta = self.client.patch(rota, headers=self.headers, json={'alteracoes': [selecao, invalido]})
            self.assertEqual(resposta.status_code, status)
            atuais = self.client.get(rota, headers=self.headers).get_json()['lancamentos']
            self.assertFalse(any(item['incluido'] for item in atuais))

        alteracoes = [selecao, {'id': id_sem_data, 'incluido': True, 'data_prevista': '2026-12-03'}]
        for _ in range(2):
            resposta = self.client.patch(rota, headers=self.headers, json={'alteracoes': alteracoes})
            self.assertEqual(resposta.status_code, 200)
        atuais = self.client.get(rota, headers=self.headers).get_json()['lancamentos']
        conta = next(item for item in atuais if item['id'] == id_conta)
        self.assertEqual((conta['data_prevista'], conta['data_vencimento']), ('2026-12-09', '2026-12-03'))

        pdf = self.client.get(f'{rota}/pdf?obra_id={self.obra_id}&de=2026-12-07&ate=2026-12-13', headers=self.headers)
        texto = PdfReader(BytesIO(pdf.data)).pages[0].extract_text()
        self.assertIn('Semana 2', texto)
        self.assertIn('Compra parcial', texto)
        self.assertIn('R$ 100,05', texto)
        self.assertNotIn('Conta sem vencimento', texto)
        with self.app.app_context():
            conta = db.session.get(Lancamento, conta_id)
            self.assertEqual(conta.data_vencimento, vencimento)
            conta.status = 'Pago'
            db.session.commit()
        atuais = self.client.get(rota, headers=self.headers).get_json()['lancamentos']
        self.assertNotIn(id_conta, {item['id'] for item in atuais})
        retirado = self.client.patch(rota, headers=self.headers,
                                     json={'alteracoes': [{'id': id_sem_data, 'incluido': False}]})
        self.assertEqual(retirado.status_code, 200)
        self.assertFalse(any(item['incluido'] for item in retirado.get_json()['lancamentos']))

    def test_previsao_da_obra_usa_saldo_dos_itens_apos_pagamentos_alocados(self):
        dia = date(2026, 12, 3)
        plano = {'semana_inicio': dia.isoformat(), 'valor_semanal_centavos': 90000}
        self.assertEqual(self.client.put(self.servico, headers=self.headers, json=plano).status_code, 200)
        with self.app.app_context():
            etapa = OrcamentoEngEtapa(obra_id=self.obra_id, codigo='01', nome='Acabamento')
            outro = Servico(obra_id=self.obra_id, nome='Outro serviço', valor_global_material=18)
            db.session.add_all([etapa, outro])
            db.session.flush()
            item = OrcamentoEngItem(etapa_id=etapa.id, descricao='Pintura', unidade='un', servico_id=self.servico_id)
            db.session.add(item)
            db.session.flush()
            pagamento = PagamentoParcelado(obra_id=self.obra_id, orcamento_item_id=item.id, descricao='Pintor',
                                            numero_parcelas=1, valor_total=50.07, valor_parcela=50.07,
                                            data_primeira_parcela=dia, status='Concluído')
            db.session.add(pagamento)
            db.session.flush()
            db.session.add_all([
                PagamentoServico(servico_id=self.servico_id, data=dia, valor_total=100, valor_pago=100,
                                  tipo_pagamento='material'),
                Lancamento(obra_id=self.obra_id, orcamento_item_id=item.id, servico_id=outro.id, data=dia,
                           tipo='Material', descricao='Compra vinculada ao item', valor_total=400, valor_pago=80.08),
                ParcelaIndividual(pagamento_parcelado_id=pagamento.id, numero_parcela=1, data_vencimento=dia,
                                  valor_parcela=50.07, status='Pago'),
                Lancamento(obra_id=self.obra_id, orcamento_item_id=item.id, data=dia, tipo='Material',
                           descricao='Pintor (Parcela 1/1)', valor_total=50.07, valor_pago=50.07, status='Pago'),
                PagamentoFuturo(obra_id=self.obra_id, orcamento_item_id=item.id, descricao='Material adiantado',
                                data_vencimento=dia, valor=30, status='Pago'),
                Boleto(obra_id=self.obra_id, vinculado_servico_id=outro.id, data_vencimento=dia, valor=20, status='Pago'),
                Boleto(obra_id=self.obra_id, orcamento_item_id=item.id, data_vencimento=dia, valor=70, status='Pendente'),
            ])
            outro_id = outro.id
            db.session.commit()

        itens = {item['id']: item for item in self.client.get(self.rota, headers=self.headers).get_json()['servicos']}
        self.assertEqual(itens[self.servico_id]['total_centavos'], 100015)
        self.assertEqual(itens[self.servico_id]['pago_centavos'], 26015)
        self.assertEqual(itens[self.servico_id]['saldo_centavos'], 74000)
        self.assertEqual(itens[outro_id]['saldo_centavos'], 0)
        self.assertEqual(self.client.put(self.servico, headers=self.headers, json=plano).status_code, 400)
        pdf = self.client.get(f'{self.rota}/pdf?de=2026-12-03&ate=2026-12-10', headers=self.headers)
        texto = PdfReader(BytesIO(pdf.data)).pages[0].extract_text()
        self.assertIn('Total previsto no período: R$ 740,00', texto)
        self.assertNotIn('Semana 2', texto)
        grupo = self.client.post(f'{self.rota}/grupos', headers=self.headers, json={
            'nome': 'Acabamento', 'servico_ids': [self.servico_id, outro_id],
        }).get_json()
        self.assertEqual(grupo['saldo_centavos'], 74000)

    def test_valida_datas_e_valores(self):
        for valor in (True, 0, -1, 300.5, 100016):
            resposta = self.client.put(self.servico, headers=self.headers, json={
                'semana_inicio': '2026-12-03', 'valor_semanal_centavos': valor,
            })
            self.assertEqual(resposta.status_code, 400)
        for inicio in ('2026-02-30', '10000-01-01'):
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
        self.assertEqual(salvo.get_json()['residual_centavos'], 50015)
        atuais = self.client.get(self.rota, headers=self.headers).get_json()
        self.assertEqual(atuais['grupos'][0], salvo.get_json())
        self.assertEqual(next(s for s in atuais['servicos'] if s['id'] == self.servico_id)['previsao'],
                         salvo.get_json()['previsao'])
        pdf = self.client.get(f'{self.rota}/pdf?de=2026-12-03&ate=2026-12-03', headers=self.headers)
        texto = PdfReader(BytesIO(pdf.data)).pages[0].extract_text()
        self.assertIn('Pintura e materiais', texto)
        self.assertIn('Total previsto no período: R$ 800,00', texto)
        self.assertEqual(self.client.delete(rota_grupo, headers=self.headers).status_code, 204)
        atuais = self.client.get(self.rota, headers=self.headers).get_json()
        self.assertEqual(atuais['grupos'], [])
        self.assertTrue(next(s for s in atuais['servicos'] if s['id'] == self.servico_id)['previsao'])
        self.assertEqual(self.client.post(rota_grupos, json=dados, headers=self.headers).status_code, 201)

    def test_pdf_respeita_dias_e_conserva_a_numeracao_da_semana(self):
        manual = f'{self.rota}/desembolsos'
        dados = {'tipo': 'servico', 'item_id': self.servico_id, 'data': '2026-12-03', 'valor_centavos': 30000}
        self.assertEqual(self.client.post(manual, json=dados, headers=self.headers).status_code, 201)
        rota = f'{self.rota}/pdf'
        sem_previsao = self.client.get(f'{rota}?de=2026-12-07&ate=2026-12-20', headers=self.headers)
        self.assertIn('Sem desembolsos', PdfReader(BytesIO(sem_previsao.data)).pages[0].extract_text())
        self.assertEqual(self.client.post(manual, json=dados, headers=self.headers).status_code, 400)
        dados.update(data='2026-12-17', valor_centavos=70016)
        self.assertEqual(self.client.post(manual, json=dados, headers=self.headers).status_code, 400)
        dados['valor_centavos'] = 30000
        segundo = self.client.post(manual, json=dados, headers=self.headers)
        self.assertEqual(segundo.status_code, 201)
        item = segundo.get_json()['servicos'][0]
        self.assertEqual(item['residual_centavos'], 40015)
        self.assertEqual([linha['data'] for linha in item['desembolsos']], ['2026-12-03', '2026-12-17'])
        self.assertEqual(self.client.get(f'{rota}?de=2026-12-17&ate=2026-12-10', headers=self.headers).status_code, 400)
        parcial = self.client.get(f'{rota}?de=2026-12-17&ate=2026-12-17', headers=self.headers)
        self.assertEqual(parcial.status_code, 200)
        self.assertEqual(parcial.mimetype, 'application/pdf')
        texto = PdfReader(BytesIO(parcial.data)).pages[0].extract_text()
        self.assertIn('Semana 2', texto)
        self.assertIn('Total previsto no período: R$ 300,00', texto)
        self.assertIn('17/12/2026', texto)
        self.assertNotIn('03/12/2026', texto)
        self.assertNotIn('10/12/2026', texto)
        detalhe = f"{manual}/{item['desembolsos'][1]['id']}"
        alterado = self.client.put(detalhe, json={'data': '2026-12-21', 'valor_centavos': 12500}, headers=self.headers)
        self.assertEqual(alterado.status_code, 200)
        self.assertEqual(alterado.get_json()['servicos'][0]['residual_centavos'], 57515)
        removido = self.client.delete(detalhe, headers=self.headers)
        self.assertEqual(removido.get_json()['servicos'][0]['residual_centavos'], 70015)


if __name__ == '__main__':
    unittest.main()
