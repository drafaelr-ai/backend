"""
Smoke local do diário por dia com várias atividades — SQLite, sem rede.

O diário passou a ser do DIA: um dia tem um cabeçalho (descrição, clima,
equipe) e dentro dele N atividades, cada uma com responsável, observações e
fotos. Cada atividade continua sendo uma linha de diario_obra; o que mudou é
quem valida o quê e como o PDF monta isso.

Cobre:
  - descrição do dia com piso de 20 caracteres, e sempre 400 (nunca 422, que
    desloga o cliente — docs/CONVENCOES.md);
  - atividade (título) obrigatória;
  - PUT parcial de entrada antiga não é recusado por campo que não veio;
  - responsável gravado na entrada;
  - planejamento_atividade_id só aceito se a atividade for da MESMA obra;
  - lista de atividades do planejamento para o formulário, sem apontamentos;
  - PDF: cabeçalho do dia sai uma vez, atividades saem todas;
  - PDF: dia antigo com descrições diferentes por entrada não perde nenhuma.

Uso: cd backend && python scripts/smoke_diario_atividades_local.py
"""
import os
import sys
from datetime import date

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pdfplumber
from flask import Flask
from flask_jwt_extended import create_access_token

from extensions import db, jwt
import models  # noqa: F401 — registra os models no metadata
from models import User, Obra
from models.diario_obra import DiarioObra
from models.planejamento_atividade import PlanejamentoAtividade
from routes import diario as rota_diario

app = Flask(__name__)
app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:///:memory:'
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
app.config['JWT_SECRET_KEY'] = 'smoke-test-secret'
db.init_app(app)
jwt.init_app(app)
app.register_blueprint(rota_diario.diario_bp)

TABELAS = [
    'user',
    'user_obra_association',
    'obra',
    'orcamento_eng_etapa',
    'orcamento_eng_item',
    'cronograma_obra',
    'planejamento_atividade',
    'planejamento_apontamento',
    'planejamento_restricao',
    'diario_obra',
    'diario_imagens',
]

PASS = []
FAIL = []


def check(label, condition, detail=''):
    if condition:
        PASS.append(label)
        print(f'  PASS  {label}')
    else:
        FAIL.append(label)
        print(f'  FAIL  {label}  {detail}')


def auth(uid):
    with app.app_context():
        return {'Authorization': f'Bearer {create_access_token(identity=str(uid))}'}


def texto_do_pdf(resposta):
    caminho = os.path.join(TEMP, 'relatorio.pdf')
    with open(caminho, 'wb') as arq:
        arq.write(resposta.data)
    with pdfplumber.open(caminho) as pdf:
        return '\n'.join((p.extract_text() or '') for p in pdf.pages)


DESCRICAO_OK = 'Concretagem da laje do segundo pavimento, sem chuva.'

with app.app_context():
    db.metadata.create_all(bind=db.engine,
                           tables=[db.metadata.tables[t] for t in TABELAS])

    dono = User(username='diego', role='master')
    dono.set_password('smoke123')
    db.session.add(dono)

    # Usuário comum, sem nenhuma obra liberada: serve para provar o 403.
    estranho = User(username='visitante', role='usuario')
    estranho.set_password('smoke123')
    db.session.add(estranho)
    db.session.commit()
    ID_DONO, ID_ESTRANHO = dono.id, estranho.id

    obra = Obra(nome='Igaratá 5c')
    outra = Obra(nome='Obra do vizinho')
    db.session.add_all([obra, outra])
    db.session.commit()
    ID_OBRA, ID_OUTRA = obra.id, outra.id

    planejada = PlanejamentoAtividade(
        obra_id=ID_OBRA, titulo='Concretagem da laje', etapa_nome='Estrutura',
        responsavel='Equipe B', status='em_andamento')
    alheia = PlanejamentoAtividade(
        obra_id=ID_OUTRA, titulo='Atividade de outra obra', status='pronto')
    db.session.add_all([planejada, alheia])
    db.session.commit()
    ID_PLANEJADA, ID_ALHEIA = planejada.id, alheia.id

    # Entrada antiga, de antes da regra dos 20 caracteres.
    antiga = DiarioObra(obra_id=ID_OBRA, data=date(2026, 11, 3),
                        titulo='Serviço antigo', descricao='curto')
    db.session.add(antiga)
    db.session.commit()
    ID_ANTIGA = antiga.id

cli = app.test_client()
H = auth(ID_DONO)
import tempfile  # noqa: E402 — só é usado daqui para baixo
TEMP = tempfile.mkdtemp(prefix='smoke_diario_ativ_')

print('\n--- 1. Descrição do dia tem piso de caracteres ---')
r = cli.post(f'/obras/{ID_OBRA}/diario', headers=H, json={
    'data': '2026-12-10', 'titulo': 'Atividade X', 'descricao': ''})
check('descrição vazia é recusada', r.status_code == 400, r.status_code)
check('e o erro é 400, nunca 422', r.status_code != 422, r.status_code)
check('o erro aponta o campo', r.get_json().get('campo') == 'descricao', r.get_json())

curta = 'a' * (rota_diario.MIN_DESCRICAO_DIARIO - 1)
r = cli.post(f'/obras/{ID_OBRA}/diario', headers=H, json={
    'data': '2026-12-10', 'titulo': 'Atividade X', 'descricao': curta})
check('um caractere abaixo do piso é recusado', r.status_code == 400, r.status_code)

no_limite = 'a' * rota_diario.MIN_DESCRICAO_DIARIO
r = cli.post(f'/obras/{ID_OBRA}/diario', headers=H, json={
    'data': '2026-12-10', 'titulo': 'Atividade no limite', 'descricao': no_limite})
check('exatamente no piso passa', r.status_code == 201, r.status_code)

r = cli.post(f'/obras/{ID_OBRA}/diario', headers=H, json={
    'data': '2026-12-10', 'titulo': 'Atividade X',
    'descricao': '   ' + curta + '   '})
check('espaço em volta não conta como texto', r.status_code == 400, r.status_code)

print('\n--- 2. A atividade é obrigatória ---')
r = cli.post(f'/obras/{ID_OBRA}/diario', headers=H, json={
    'data': '2026-12-10', 'titulo': '   ', 'descricao': DESCRICAO_OK})
check('título em branco é recusado', r.status_code == 400, r.status_code)
check('e o erro aponta o título', r.get_json().get('campo') == 'titulo', r.get_json())

print('\n--- 3. Responsável e vínculo com o planejamento ---')
r = cli.post(f'/obras/{ID_OBRA}/diario', headers=H, json={
    'data': '2026-12-10', 'titulo': 'Concretagem da laje',
    'descricao': DESCRICAO_OK, 'responsavel': 'Equipe B',
    'observacoes': 'Caminhão atrasou 40 minutos.',
    'planejamento_atividade_id': ID_PLANEJADA})
check('entrada com responsável é criada', r.status_code == 201, r.status_code)
criada = r.get_json().get('entrada', {})
ID_CRIADA = criada.get('id')
check('o responsável volta no corpo', criada.get('responsavel') == 'Equipe B', criada)
check('o vínculo com o planejamento é guardado',
      criada.get('planejamento_atividade_id') == ID_PLANEJADA, criada)

r = cli.post(f'/obras/{ID_OBRA}/diario', headers=H, json={
    'data': '2026-12-10', 'titulo': 'Tentativa de ponteiro cruzado',
    'descricao': DESCRICAO_OK, 'planejamento_atividade_id': ID_ALHEIA})
check('atividade de outra obra não é aceita como vínculo',
      r.get_json().get('entrada', {}).get('planejamento_atividade_id') is None,
      r.get_json())

r = cli.post(f'/obras/{ID_OBRA}/diario', headers=H, json={
    'data': '2026-12-10', 'titulo': 'Id inventado',
    'descricao': DESCRICAO_OK, 'planejamento_atividade_id': 'abc'})
check('id que não é número não derruba o POST', r.status_code == 201, r.status_code)

print('\n--- 4. PUT parcial não é recusado por campo que não veio ---')
r = cli.put(f'/diario/{ID_ANTIGA}', headers=H, json={'clima': 'Nublado'})
check('entrada antiga aceita atualização parcial', r.status_code == 200, r.status_code)
check('e o clima foi gravado',
      r.get_json().get('entrada', {}).get('clima') == 'Nublado', r.get_json())

r = cli.put(f'/diario/{ID_ANTIGA}', headers=H, json={'descricao': 'ainda curto'})
check('mas descrição curta enviada de propósito é recusada',
      r.status_code == 400, r.status_code)

r = cli.put(f'/diario/{ID_CRIADA}', headers=H, json={'responsavel': 'Equipe C'})
check('responsável pode ser trocado depois',
      r.get_json().get('entrada', {}).get('responsavel') == 'Equipe C', r.get_json())

print('\n--- 5. Lista de atividades do planejamento para o formulário ---')
r = cli.get(f'/obras/{ID_OBRA}/diario/atividades-planejadas', headers=H)
check('a lista responde 200', r.status_code == 200, r.status_code)
atividades = r.get_json().get('atividades', [])
check('traz a atividade da obra', [a['titulo'] for a in atividades] == ['Concretagem da laje'],
      atividades)
check('com a etapa e o responsável do planejamento',
      atividades and atividades[0]['etapa_nome'] == 'Estrutura'
      and atividades[0]['responsavel'] == 'Equipe B', atividades)
check('e sem arrastar apontamentos nem restrições',
      atividades and 'apontamentos' not in atividades[0], atividades)
check('atividade de outra obra não vaza para esta lista',
      all(a['id'] != ID_ALHEIA for a in atividades), atividades)

r = cli.get(f'/obras/{ID_OBRA}/diario/atividades-planejadas', headers=auth(ID_ESTRANHO))
check('quem não é da obra recebe 403', r.status_code == 403, r.status_code)
r = cli.get(f'/obras/{ID_OBRA}/diario/atividades-planejadas')
check('sem JWT recebe 401', r.status_code == 401, r.status_code)

print('\n--- 6. PDF: o cabeçalho do dia sai uma vez, as atividades saem todas ---')
with app.app_context():
    db.session.query(DiarioObra).delete()
    for titulo, responsavel in [('Assoalho da piscina', 'Equipe A'),
                                ('Ferragem da piscina', 'Equipe B'),
                                ('Blocos do baldrame', 'Equipe C')]:
        db.session.add(DiarioObra(
            obra_id=ID_OBRA, data=date(2026, 12, 9), titulo=titulo,
            descricao='Dia seco, concretagem liberada pela manhã.',
            equipe_presente='João, Maria, Pedro', clima='Ensolarado',
            responsavel=responsavel,
            observacoes=f'Observação de {titulo}'))
    db.session.commit()

r = cli.get(f'/obras/{ID_OBRA}/diario/relatorio'
            '?data_inicio=2026-12-09&data_fim=2026-12-09', headers=H)
check('o relatório do dia responde 200', r.status_code == 200, r.status_code)
texto = texto_do_pdf(r)
check('a descrição do dia aparece uma vez só',
      texto.count('Dia seco, concretagem liberada pela manhã.') == 1,
      texto.count('Dia seco, concretagem liberada pela manhã.'))
check('a equipe do dia aparece uma vez só',
      texto.count('João, Maria, Pedro') == 1, texto.count('João, Maria, Pedro'))
check('o clima do dia aparece uma vez só',
      texto.count('Clima: Ensolarado') == 1, texto.count('Clima: Ensolarado'))
check('o cabeçalho diz quantas atividades tem o dia',
      '3 atividades' in texto, texto[:400])
check('as três atividades saem no PDF',
      all(t in texto for t in ('Assoalho da piscina', 'Ferragem da piscina',
                               'Blocos do baldrame')), texto[:600])
check('cada atividade sai com o seu responsável',
      all(f'Responsável: Equipe {letra}' in texto for letra in 'ABC'), texto[:900])
check('e com as suas observações',
      all(f'Observação de {t}' in texto for t in ('Assoalho da piscina',
                                                  'Ferragem da piscina',
                                                  'Blocos do baldrame')), texto[:900])

print('\n--- 7. Dia antigo com descrições diferentes não perde nenhuma ---')
with app.app_context():
    db.session.query(DiarioObra).delete()
    for i in (1, 2):
        db.session.add(DiarioObra(
            obra_id=ID_OBRA, data=date(2026, 10, 5), titulo=f'Serviço antigo {i}',
            descricao=f'Texto exclusivo da entrada antiga numero {i}'))
    db.session.commit()

r = cli.get(f'/obras/{ID_OBRA}/diario/relatorio'
            '?data_inicio=2026-10-05&data_fim=2026-10-05', headers=H)
texto = texto_do_pdf(r)
check('a descrição da primeira entrada antiga continua no PDF',
      'Texto exclusivo da entrada antiga numero 1' in texto, texto[:600])
check('a da segunda também — nada foi engolido pelo agrupamento',
      'Texto exclusivo da entrada antiga numero 2' in texto, texto[:600])

print(f'\n=== {len(PASS)} PASS / {len(FAIL)} FAIL ===')
if FAIL:
    for f in FAIL:
        print(f'  - {f}')
    sys.exit(1)
