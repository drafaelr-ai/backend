"""
Smoke local do aviso de diário novo — SQLite in-memory, sem rede.

Criar uma entrada no diário não avisava ninguém, em canal nenhum. O pedido foi
que o celular avise quando um diário novo for aberto. Como criar_notificacao já
espelha no sino, no Telegram e no push nativo, o aviso sai nos três de uma vez
— mas quem recebe e quantas vezes é o que importa aqui:

  - o diário é DO DIA: cinco atividades lançadas no dia 9 não podem virar cinco
    notificações no celular de todo mundo. Avisa quem abre o dia;
  - quem é avisado tem que espelhar quem tem acesso à obra. Foi o descasamento
    entre "quem pode aprovar" e "quem é avisado" que deixou solicitação parada
    sem ninguém saber (B-13), e não vale repetir o erro aqui.

Nenhum cenário toca a rede: o envio do push é interceptado.

Uso: cd backend && python scripts/smoke_diario_aviso_local.py
"""
import os
import sys
from datetime import date

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from flask import Flask
from flask_jwt_extended import create_access_token

from extensions import db, jwt
import models  # noqa: F401 — registra os models no metadata
from models import User, Obra, Notificacao, DispositivoPush
from models.diario_obra import DiarioObra
from routes.diario import diario_bp
from routes.notificacoes import notificacoes_bp
from services import push_service, telegram_service

app = Flask(__name__)
app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:///:memory:'
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
app.config['JWT_SECRET_KEY'] = 'smoke-test-secret'
db.init_app(app)
jwt.init_app(app)
app.register_blueprint(diario_bp)
app.register_blueprint(notificacoes_bp)

TABELAS = ['user', 'user_obra_association', 'obra', 'notificacao',
           'dispositivo_push', 'diario_obra', 'diario_imagens']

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


# Push nunca sai para a rede neste teste.
ENVIOS = []
push_service._enviar_um = lambda ta, pid, tok, titulo, corpo, dados: (
    ENVIOS.append({'token': tok, 'titulo': titulo, 'corpo': corpo, 'dados': dados}) or (True, None))
push_service._access_token = lambda: 'access-token-de-teste'
push_service.configurado = lambda: True
# _despachar lê o project_id da credencial e desiste calado se não houver;
# sem isto o teste passaria verde sem nunca ter exercitado um envio.
push_service._credenciais = lambda: {'project_id': 'projeto-de-teste'}

# notificar_usuario dispara thread daemon — num teste isso vira corrida com o
# relógio. Trocado por uma versão síncrona que chama o MESMO _despachar, para
# as asserções valerem sobre o envio de verdade (token escolhido, módulo que o
# toque abre) e não sobre quem correu mais rápido.
_despachar_real = push_service._despachar
push_service.notificar_usuario = (
    lambda usuario_id, titulo, mensagem=None, tipo=None, notificacao_id=None, obra_id=None:
    _despachar_real(app, usuario_id, titulo, mensagem, tipo, notificacao_id, obra_id))

# Telegram também fica fora da rede; aqui só interessa a categoria escolhida.
telegram_service.notificar_usuario = lambda *a, **k: None


def avisos(tipo='diario_nova_entrada'):
    with app.app_context():
        return Notificacao.query.filter_by(tipo=tipo).all()


with app.app_context():
    db.metadata.create_all(bind=db.engine,
                           tables=[db.metadata.tables[t] for t in TABELAS])

    def cria(username, role):
        u = User(username=username, role=role)
        u.set_password('smoke123')
        db.session.add(u)
        return u

    master = cria('diego', 'master')
    admin = cria('ana', 'administrador')
    encarregado = cria('joao', 'comum')       # tem acesso à obra
    de_fora = cria('pedro', 'comum')          # NÃO tem acesso
    autor = cria('marcos', 'comum')           # quem lança o diário
    db.session.commit()

    obra = Obra(nome='Igaratá 5c')
    db.session.add(obra)
    db.session.commit()
    obra.usuarios_permitidos.append(encarregado)
    obra.usuarios_permitidos.append(autor)
    db.session.commit()

    ID_MASTER, ID_ADMIN = master.id, admin.id
    ID_ENCARREGADO, ID_DE_FORA, ID_AUTOR = encarregado.id, de_fora.id, autor.id
    ID_OBRA = obra.id

    db.session.add(DispositivoPush(usuario_id=ID_MASTER, token='aparelho-do-diego',
                                   plataforma='android'))
    db.session.commit()

cli = app.test_client()


def nova_entrada(titulo, dia, quem=None):
    # A descrição do dia tem piso de MIN_DESCRICAO_DIARIO caracteres; sem ela
    # o POST para em 400 antes de chegar ao aviso, que é o que se testa aqui.
    return cli.post(f'/obras/{ID_OBRA}/diario',
                    json={'data': dia, 'titulo': titulo,
                          'descricao': 'Dia de trabalho normal no canteiro.'},
                    headers=auth(quem or ID_AUTOR))


print('\n--- 1. Abrir o diário do dia avisa a equipe ---')
r = nova_entrada('Assoalho e formas da piscina', '2026-12-09')
check('POST cria a entrada (201)', r.status_code == 201, f'{r.status_code} {r.data[:200]}')
destinatarios = sorted(n.usuario_destino_id for n in avisos())
check('avisa master, administrador e quem tem acesso à obra',
      destinatarios == sorted([ID_MASTER, ID_ADMIN, ID_ENCARREGADO]),
      f'avisados: {destinatarios}')
check('não avisa quem não tem acesso à obra', ID_DE_FORA not in destinatarios)
check('não avisa quem lançou', ID_AUTOR not in destinatarios)

with app.app_context():
    n = Notificacao.query.filter_by(tipo='diario_nova_entrada').first()
    check('o título nomeia a obra', n.titulo == 'Novo diário de obras — Igaratá 5c', n.titulo)
    check('a mensagem traz data, atividade e autor',
          '09/12/2026' in n.mensagem and 'Assoalho' in n.mensagem and 'marcos' in n.mensagem,
          n.mensagem)
    check('aponta para a obra', n.obra_id == ID_OBRA)

print('\n--- 2. Chega no celular, no canal certo ---')
check('o push saiu para o aparelho registrado',
      [e['token'] for e in ENVIOS] == ['aparelho-do-diego'], f'{ENVIOS}')
check('o toque abre o módulo de obras',
      ENVIOS and ENVIOS[0]['dados'].get('modulo') == 'obras',
      f"{ENVIOS[0]['dados'] if ENVIOS else None}")
check('o Telegram classifica como "Diário de obras"',
      telegram_service.categoria_do_tipo('diario_nova_entrada') == 'diario',
      telegram_service.categoria_do_tipo('diario_nova_entrada'))
check('e a categoria existe para a pessoa escolher',
      'diario' in telegram_service.CATEGORIAS)

print('\n--- 3. As atividades seguintes do mesmo dia entram caladas ---')
antes = len(avisos())
envios_antes = len(ENVIOS)
r = nova_entrada('Montagem da ferragem da piscina', '2026-12-09')
check('segunda atividade do dia é criada', r.status_code == 201, f'{r.status_code}')
check('e não gera aviso nenhum', len(avisos()) == antes, f'{len(avisos())} vs {antes}')
check('nem push', len(ENVIOS) == envios_antes)
for titulo in ('Baldrame', 'Rampa', 'Isopwall'):
    nova_entrada(titulo, '2026-12-09')
check('cinco atividades no dia 9 = um aviso por pessoa, não cinco',
      len(avisos()) == 3, f'{len(avisos())} avisos')

print('\n--- 4. Outro dia volta a avisar ---')
r = nova_entrada('Locação da obra', '2026-12-10')
check('entrada do dia 10 criada', r.status_code == 201)
check('avisa de novo', len(avisos()) == 6, f'{len(avisos())} avisos')
with app.app_context():
    ultima = Notificacao.query.filter_by(tipo='diario_nova_entrada').order_by(
        Notificacao.id.desc()).first()
    check('com a data do dia novo', '10/12/2026' in ultima.mensagem, ultima.mensagem)

print('\n--- 5. Quem não tem acesso não consegue nem lançar ---')
r = nova_entrada('Tentativa', '2026-12-11', quem=ID_DE_FORA)
check('usuário sem acesso recebe 403', r.status_code == 403, f'{r.status_code}')
r = cli.post(f'/obras/{ID_OBRA}/diario', json={'titulo': 'x'})
check('sem JWT recebe 401', r.status_code == 401, f'{r.status_code}')

print('\n--- 6. Falha no aviso não desfaz o diário ---')
import routes.diario as rota_diario
original = rota_diario.criar_notificacao
rota_diario.criar_notificacao = lambda *a, **k: (_ for _ in ()).throw(RuntimeError('banco fora'))
try:
    r = nova_entrada('Dia com aviso quebrado', '2026-12-12')
    check('a entrada é gravada mesmo assim', r.status_code == 201, f'{r.status_code} {r.data[:200]}')
    with app.app_context():
        check('e está no banco',
              DiarioObra.query.filter_by(titulo='Dia com aviso quebrado').first() is not None)
finally:
    rota_diario.criar_notificacao = original

print('\n--- 7. Teste de push responde onde está o problema ---')
r = cli.post('/notificacoes/push/teste', headers=auth(ID_MASTER))
check('POST /notificacoes/push/teste responde 200', r.status_code == 200, f'{r.status_code}')
corpo = r.get_json() or {}
check('e diz que enviou', corpo.get('ok') is True and corpo.get('enviados') == 1, f'{corpo}')

r = cli.post('/notificacoes/push/teste', headers=auth(ID_ENCARREGADO))
corpo = r.get_json() or {}
check('quem não tem aparelho recebe "sem_aparelho", não erro',
      r.status_code == 200 and corpo.get('motivo') == 'sem_aparelho', f'{r.status_code} {corpo}')
check('com explicação em português', 'Saia e entre' in (corpo.get('detalhe') or ''), f'{corpo}')

configurado_original = push_service.configurado
push_service.configurado = lambda: False
try:
    r = cli.post('/notificacoes/push/teste', headers=auth(ID_MASTER))
    corpo = r.get_json() or {}
    check('sem a chave do Firebase, diz exatamente isso',
          r.status_code == 200 and corpo.get('motivo') == 'sem_credencial', f'{corpo}')
    check('e nomeia a variável que falta',
          'FCM_CREDENTIALS_JSON' in (corpo.get('detalhe') or ''), f'{corpo}')
finally:
    push_service.configurado = configurado_original

r = cli.post('/notificacoes/push/teste')
check('sem JWT o teste recebe 401', r.status_code == 401, f'{r.status_code}')

print('\n--- 8. O teste não alcança o aparelho de outra pessoa ---')
ENVIOS.clear()
cli.post('/notificacoes/push/teste', headers=auth(ID_ENCARREGADO))
check('nada foi enviado para o aparelho do master', ENVIOS == [], f'{ENVIOS}')

print(f'\n=== {len(PASS)} PASS / {len(FAIL)} FAIL ===')
if FAIL:
    for f in FAIL:
        print(f'  - {f}')
    sys.exit(1)
