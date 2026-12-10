"""
Smoke local do relatório em PDF do diário — SQLite in-memory, sem rede.

Cobre o bug que derrubava a tela com "Sem conexão com o servidor": o laço de
imagens entregava TODAS as fotos ao reportlab de uma vez, que segurava o
bitmap descomprimido de cada uma até o doc.build(). Medido antes: 20 fotos =
549 MB de pico, numa máquina de 512 MB com dois workers. O worker morria no
meio do request e a conexão caía sem status HTTP nenhum, então o navegador não
tinha erro para mostrar — só "não consegui falar com o servidor".

Também cobre três coisas que vieram junto:
  - a legenda da foto (o comentário escrito na hora de anexar) sai no PDF;
  - texto da pessoa com "<" ou "&" não quebra mais o Paragraph do reportlab;
  - a listagem do diário não puxa mais o base64 das fotos do banco.

Uso: cd backend && python scripts/smoke_diario_pdf_local.py
"""
import base64
import io
import os
import resource
import sys
import tempfile
from datetime import date

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from flask import Flask
from flask_jwt_extended import create_access_token
from PIL import Image as PILImage
from sqlalchemy import event

from extensions import db, jwt
import models  # noqa: F401 — registra os models no metadata
from models import User, Obra
from models.diario_obra import DiarioObra
from models.diario_imagem import DiarioImagem
from routes import diario as rota_diario

app = Flask(__name__)
app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:///:memory:'
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
app.config['JWT_SECRET_KEY'] = 'smoke-test-secret'
db.init_app(app)
jwt.init_app(app)
app.register_blueprint(rota_diario.diario_bp)

TABELAS = ['user', 'user_obra_association', 'obra', 'diario_obra', 'diario_imagens']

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


def rss_mb():
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0


def pico_do_request_em_filho(url, headers):
    """Pico de memória de UM request, medido num processo separado.

    Medir no processo atual não acusa nada: ru_maxrss é marca d'água de toda
    a vida do processo, e as fotos de teste já o deixaram alto. Num filho
    recém-criado por fork o contador recomeça, então o que ele acusa acima do
    RSS herdado é o que o request realmente pediu de memória.
    """
    leitura, escrita = os.pipe()
    pid = os.fork()
    if pid == 0:                                    # filho
        os.close(leitura)
        try:
            base = rss_mb()
            cli.get(url, headers=headers)
            os.write(escrita, f'{rss_mb() - base:.1f}'.encode())
        except Exception as e:                      # pragma: no cover
            os.write(escrita, f'erro: {e}'.encode())
        finally:
            os.close(escrita)
            os._exit(0)                             # sem atexit nem teardown
    os.close(escrita)
    saida = os.read(leitura, 128).decode()
    os.close(leitura)
    os.waitpid(pid, 0)
    try:
        return float(saida)
    except ValueError:                              # pragma: no cover
        print(f'    (medição falhou: {saida})')
        return None


def foto_base64(lado=1920):
    """Foto do tamanho que o app grava: compressImages usa maxWidth 1920."""
    img = PILImage.effect_mandelbrot((lado, lado), (-2.0, -1.5, 1.0, 1.5), 60).convert('RGB')
    buf = io.BytesIO()
    img.save(buf, 'JPEG', quality=80)
    return base64.b64encode(buf.getvalue()).decode()


# Toda instrucao SQL executada, para provar o que a listagem puxa do banco.
SQL_EXECUTADO = []


with app.app_context():
    db.metadata.create_all(bind=db.engine,
                           tables=[db.metadata.tables[t] for t in TABELAS])

    @event.listens_for(db.engine, 'before_cursor_execute')
    def _registra_sql(conn, cursor, statement, parameters, context, executemany):
        SQL_EXECUTADO.append(statement)

    u = User(username='diego', role='master')
    u.set_password('smoke123')
    db.session.add(u)
    db.session.commit()
    ID_USER = u.id

    obra = Obra(nome='Igaratá 5c')
    db.session.add(obra)
    db.session.commit()
    ID_OBRA = obra.id

    FOTO = foto_base64()

    # Cinco atividades no mesmo dia, como na obra de verdade: 5+5+2+5+1 fotos.
    for titulo, qtd in [('Assoalho e formas da piscina', 5),
                        ('Montagem da ferragem da piscina', 5),
                        ('Assentamento dos blocos do baldrame', 2),
                        ('Formas e ferragens da rampa', 5),
                        ('Montagem das placas de isopwall pav 3', 1)]:
        e = DiarioObra(obra_id=ID_OBRA, data=date(2026, 12, 9), titulo=titulo,
                       descricao=f'{titulo} — descrição do dia')
        db.session.add(e)
        db.session.flush()
        for i in range(qtd):
            db.session.add(DiarioImagem(
                diario_id=e.id, arquivo_nome=f'foto{i}.jpg',
                arquivo_base64=FOTO,
                legenda=f'{titulo}: detalhe {i + 1}', ordem=i))
    db.session.commit()

cli = app.test_client()

print('\n--- 1. Listagem do diário não arrasta o base64 das fotos ---')
SQL_EXECUTADO.clear()
r = cli.get(f'/obras/{ID_OBRA}/diario', headers=auth(ID_USER))
check('GET /obras/<id>/diario responde 200', r.status_code == 200, f'{r.status_code} {r.data[:200]}')
corpo = r.get_json() or {}
check('devolve as 5 entradas do dia', len(corpo.get('entradas', [])) == 5,
      f"{len(corpo.get('entradas', []))}")
check('devolve as 18 fotos no total',
      sum(len(e.get('fotos', [])) for e in corpo.get('entradas', [])) == 18)
check('nenhum base64 vaza na resposta', b'arquivo_base64' not in r.data)
sql_imagens = [s for s in SQL_EXECUTADO if 'diario_imagens' in s]
check('houve SELECT nas imagens', len(sql_imagens) > 0)
# O nome da coluna ainda aparece dentro do length() do has_image, que o
# banco resolve sozinho. O que nao pode aparecer e a coluna crua na lista
# de selecao — e ela que traria o texto inteiro para dentro do Python.
crua = [s for s in sql_imagens if 'diario_imagens.arquivo_base64 AS' in s]
check('e nenhum traz a coluna crua do base64', crua == [],
      f'{[s[:200] for s in crua]}')
check('has_image continua True (calculado no SELECT)',
      all(f.get('has_image') is True
          for e in corpo.get('entradas', []) for f in e.get('fotos', [])))

print('\n--- 2. O PDF das 18 fotos sai, e sem estourar a memória ---')
r = cli.get(f'/obras/{ID_OBRA}/diario/relatorio', headers=auth(ID_USER))
check('GET relatorio responde 200', r.status_code == 200, f'{r.status_code} {r.data[:200]}')
check('devolve application/pdf', r.mimetype == 'application/pdf', r.mimetype)
check('o corpo é mesmo um PDF', r.data[:4] == b'%PDF', f'{r.data[:16]}')

pico_mb = pico_do_request_em_filho(f'/obras/{ID_OBRA}/diario/relatorio', auth(ID_USER))
# Caminho antigo: ~500 MB de pico com 18 fotos, numa maquina de 512 MB que
# ainda roda DOIS workers. O teto de 200 MB da folga larga sobre os ~60 MB
# medidos aqui sem deixar passar uma regressao do tamanho da antiga.
check(f'pico de memória do request sob controle ({pico_mb:.0f} MB)',
      pico_mb is not None and pico_mb < 200, f'subiu {pico_mb} MB')

print('\n--- 3. A legenda da foto aparece no PDF ---')
import pdfplumber
with pdfplumber.open(io.BytesIO(r.data)) as pdf:
    texto_pdf = '\n'.join((p.extract_text() or '') for p in pdf.pages)
check('legenda da 1a foto está no PDF',
      'Assoalho e formas da piscina: detalhe 1' in texto_pdf,
      texto_pdf[:300])
check('legenda da última atividade está no PDF',
      'Montagem das placas de isopwall pav 3: detalhe 1' in texto_pdf)
check('o nome do arquivo não polui mais o PDF quando há legenda',
      'foto0.jpg' not in texto_pdf)
check('as 18 fotos foram desenhadas',
      sum(len(p.images) for p in pdfplumber.open(io.BytesIO(r.data)).pages) == 18)

print('\n--- 4. Arquivo temporário não fica para trás ---')
sobras = [n for n in os.listdir(tempfile.gettempdir()) if n.startswith('diario_pdf_')]
check('nenhum diretório diario_pdf_* sobrou', sobras == [], f'{sobras}')

print('\n--- 5. Texto da pessoa com < e & não quebra o relatório ---')
with app.app_context():
    e = DiarioObra(obra_id=ID_OBRA, data=date(2026, 12, 10),
                   titulo='Concreto < 25 MPa & aditivo',
                   descricao='Resistência < projeto.\nSegunda linha.',
                   observacoes='A & B <não conforme>')
    db.session.add(e)
    db.session.flush()
    db.session.add(DiarioImagem(diario_id=e.id, arquivo_nome='x.jpg',
                                arquivo_base64=FOTO,
                                legenda='Fissura < 0,3 mm & umidade', ordem=0))
    db.session.commit()
r = cli.get(f'/obras/{ID_OBRA}/diario/relatorio?data_inicio=2026-12-10&data_fim=2026-12-10',
            headers=auth(ID_USER))
check('relatório com < e & responde 200', r.status_code == 200, f'{r.status_code} {r.data[:200]}')
check('e é um PDF de verdade', r.data[:4] == b'%PDF')
with pdfplumber.open(io.BytesIO(r.data)) as pdf:
    texto2 = '\n'.join((p.extract_text() or '') for p in pdf.pages)
check('o texto com < e & saiu literal', 'Concreto < 25 MPa & aditivo' in texto2, texto2[:300])
check('a legenda com < e & saiu literal', 'Fissura < 0,3 mm & umidade' in texto2)
check('a quebra de linha virou linha nova', 'Segunda linha.' in texto2)

print('\n--- 6. Filtro por data devolve só o dia pedido ---')
r9 = cli.get(f'/obras/{ID_OBRA}/diario/relatorio?data_inicio=2026-12-09&data_fim=2026-12-09',
             headers=auth(ID_USER))
check('relatório do dia 9 responde 200', r9.status_code == 200, f'{r9.status_code}')
with pdfplumber.open(io.BytesIO(r9.data)) as pdf:
    t9 = '\n'.join((p.extract_text() or '') for p in pdf.pages)
check('traz as atividades do dia 9', 'Assoalho e formas da piscina' in t9)
check('e não traz as do dia 10', 'Concreto < 25 MPa' not in t9)

print('\n--- 7. Anexo PDF não é mais tratado como imagem quebrada ---')
with app.app_context():
    e = DiarioObra(obra_id=ID_OBRA, data=date(2026, 12, 11), titulo='Com anexo PDF')
    db.session.add(e)
    db.session.flush()
    db.session.add(DiarioImagem(diario_id=e.id, arquivo_nome='memorial.pdf',
                                arquivo_base64=base64.b64encode(b'%PDF-1.4 fake').decode(),
                                legenda='Memorial descritivo', ordem=0))
    db.session.commit()
r = cli.get(f'/obras/{ID_OBRA}/diario/relatorio?data_inicio=2026-12-11&data_fim=2026-12-11',
            headers=auth(ID_USER))
check('relatório com anexo PDF responde 200', r.status_code == 200, f'{r.status_code}')
with pdfplumber.open(io.BytesIO(r.data)) as pdf:
    t11 = '\n'.join((p.extract_text() or '') for p in pdf.pages)
check('anexo PDF vira uma linha, não "Erro ao carregar imagem"',
      'Anexo em PDF: Memorial descritivo' in t11 and 'Erro ao carregar' not in t11,
      t11[:300])

print('\n--- 8. Foto corrompida não derruba o relatório inteiro ---')
with app.app_context():
    e = DiarioObra(obra_id=ID_OBRA, data=date(2026, 12, 12), titulo='Com foto corrompida')
    db.session.add(e)
    db.session.flush()
    db.session.add(DiarioImagem(diario_id=e.id, arquivo_nome='quebrada.jpg',
                                arquivo_base64='nao-e-base64-de-imagem', ordem=0))
    db.session.add(DiarioImagem(diario_id=e.id, arquivo_nome='boa.jpg',
                                arquivo_base64=FOTO, legenda='Essa está boa', ordem=1))
    db.session.commit()
r = cli.get(f'/obras/{ID_OBRA}/diario/relatorio?data_inicio=2026-12-12&data_fim=2026-12-12',
            headers=auth(ID_USER))
check('relatório com foto corrompida responde 200', r.status_code == 200, f'{r.status_code}')
with pdfplumber.open(io.BytesIO(r.data)) as pdf:
    paginas = list(pdf.pages)
    t12 = '\n'.join((p.extract_text() or '') for p in paginas)
    imagens12 = sum(len(p.images) for p in paginas)
check('avisa qual foto falhou', 'quebrada.jpg' in t12, t12[:300])
check('e desenha a foto boa mesmo assim', imagens12 == 1, f'{imagens12} imagem(ns)')

print('\n--- 9. Teto de fotos protege o worker do timeout ---')
limite_original = rota_diario.MAX_FOTOS_PDF
rota_diario.MAX_FOTOS_PDF = 3
try:
    r = cli.get(f'/obras/{ID_OBRA}/diario/relatorio?data_inicio=2026-12-09&data_fim=2026-12-09',
                headers=auth(ID_USER))
    check('com teto baixo ainda responde 200', r.status_code == 200, f'{r.status_code}')
    with pdfplumber.open(io.BytesIO(r.data)) as pdf:
        paginas = list(pdf.pages)
        tt = '\n'.join((p.extract_text() or '') for p in paginas)
        check('desenha só até o teto', sum(len(p.images) for p in paginas) == 3,
              f'{sum(len(p.images) for p in paginas)}')
    check('e avisa quantas ficaram de fora', 'Outras 15 ficaram de fora' in tt, tt[-400:])
    check('o texto das atividades continua completo',
          'Montagem das placas de isopwall pav 3' in tt)
finally:
    rota_diario.MAX_FOTOS_PDF = limite_original

print('\n--- 10. Acesso continua barrado para quem não é da obra ---')
with app.app_context():
    estranho = User(username='estranho', role='comum')
    estranho.set_password('x')
    db.session.add(estranho)
    db.session.commit()
    ID_ESTRANHO = estranho.id
r = cli.get(f'/obras/{ID_OBRA}/diario/relatorio', headers=auth(ID_ESTRANHO))
check('usuário sem acesso à obra recebe 403', r.status_code == 403, f'{r.status_code}')
r = cli.get(f'/obras/{ID_OBRA}/diario/relatorio')
check('sem JWT recebe 401', r.status_code == 401, f'{r.status_code}')

print(f'\n=== {len(PASS)} PASS / {len(FAIL)} FAIL ===')
if FAIL:
    for f in FAIL:
        print(f'  - {f}')
    sys.exit(1)
