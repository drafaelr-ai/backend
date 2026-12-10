import io
import os
import base64
import logging
import shutil
import tempfile
import traceback
from datetime import datetime
from xml.sax.saxutils import escape

from flask import Blueprint, request, jsonify, make_response, send_file
from flask_jwt_extended import jwt_required, get_jwt_identity
from PIL import Image as PILImage, ImageOps
from sqlalchemy import func
from sqlalchemy.orm import defer, selectinload

from extensions import db
from models.diario_obra import DiarioObra
from models.diario_imagem import DiarioImagem
from models.obra import Obra
from models.planejamento_atividade import PlanejamentoAtividade
from models.user import User
from reportlab.lib.pagesizes import A4
from reportlab.lib import colors
from reportlab.lib.units import cm
from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer, Image
from reportlab.lib.styles import getSampleStyleSheet
from services import get_current_user, user_has_access_to_obra
from services.notificacao_service import criar_notificacao

logger = logging.getLogger(__name__)

diario_bp = Blueprint('diario', __name__)

# Fotos do PDF: por que reduzir antes e abrir com lazy=2.
#
# O laco antigo decodificava o base64 de TODAS as fotos e entregava cada uma ao
# reportlab como BytesIO. O reportlab segura o bitmap descomprimido ate o
# doc.build(), e um JPEG de 1920x1920 vira ~11 MB crus. Medido aqui com 20
# fotos: 549 MB de pico. A maquina do Fly tem 512 MB para DOIS workers
# (fly.obraly.toml + Dockerfile.obraly), entao o worker morria no meio do
# request — a conexao caia sem status HTTP nenhum e o navegador so conseguia
# dizer "Sem conexao com o servidor".
#
# Agora cada foto e reduzida com o Pillow, gravada em arquivo temporario e
# passada com lazy=2, que faz o reportlab abrir o arquivo so na hora de
# desenhar a pagina e fechar depois. Medido: 78 MB com 20 fotos e 86 MB com 60
# — plano. 1400 px numa largura de 15 cm da ~237 dpi, bem acima do que o papel
# resolve.
LADO_MAX_FOTO_PDF = 1400
QUALIDADE_FOTO_PDF = 75

# Teto de seguranca. Com lazy=2 a memoria parou de crescer, mas o tempo cresce
# (~0,1 s por foto so no redimensionamento) e o gunicorn mata o worker em 120 s
# (Dockerfile.obraly). Sem teto, um diario de centenas de fotos voltaria a
# derrubar a conexao — por tempo em vez de memoria. Passando disto o PDF sai
# inteiro no texto e diz, no proprio documento, quantas fotos ficaram de fora.
MAX_FOTOS_PDF = 150

# A descricao e o que sobra do dia quando ninguem lembra mais da obra. Uma
# linha de tres palavras nao serve de registro, entao ha um piso. 20
# caracteres e curto o bastante para nao atrapalhar quem esta com o celular na
# mao no canteiro, e longo o bastante para exigir uma frase.
MIN_DESCRICAO_DIARIO = 20


def _texto_limpo(valor):
    return (valor or '').strip()


def _erro_de_titulo(titulo):
    if not _texto_limpo(titulo):
        return 'titulo', 'Informe a atividade.'
    return None


def _erro_de_descricao(descricao):
    texto = _texto_limpo(descricao)
    if len(texto) < MIN_DESCRICAO_DIARIO:
        return 'descricao', (
            'Descreva o dia com pelo menos '
            f'{MIN_DESCRICAO_DIARIO} caracteres.'
        )
    return None


def _bloco_do_dia(story, styles, mostrados, rotulo, valor):
    """Escreve um campo do dia uma vez so.

    Os campos do dia (descricao, equipe, equipamentos) sao gravados iguais em
    todas as entradas daquele dia, entao `mostrados` corta a repeticao.
    Entradas antigas, de antes do formulario por dia, trazem textos diferentes
    em cada uma — e essas continuam saindo inteiras, sob a sua atividade.
    """
    texto = (valor or '').strip()
    if not texto or (rotulo, texto) in mostrados:
        return
    mostrados.add((rotulo, texto))
    story.append(Paragraph(f"<b>{rotulo}:</b>", styles['Normal']))
    story.append(Paragraph(_texto_pdf(texto), styles['Normal']))
    story.append(Spacer(1, 0.3 * cm))


def _linha_do_clima(story, styles, mostrados, entrada):
    partes = []
    if entrada.clima:
        partes.append(f"Clima: {entrada.clima}")
    if entrada.temperatura:
        partes.append(f"Temperatura: {entrada.temperatura}")
    texto = " | ".join(partes)
    if not texto or ('clima', texto) in mostrados:
        return
    mostrados.add(('clima', texto))
    story.append(Paragraph(_texto_pdf(texto), styles['Normal']))
    story.append(Spacer(1, 0.2 * cm))


def _resposta_de_erro(problema):
    """400 sempre. 422 derruba a sessao no cliente (docs/CONVENCOES.md)."""
    campo, mensagem = problema
    return jsonify({'erro': mensagem, 'campo': campo}), 400


def _texto_pdf(valor):
    """Texto da pessoa pronto para um Paragraph do reportlab.

    O Paragraph interpreta mini-HTML, entao um "<" ou um "&" solto na
    descricao derrubava o relatorio inteiro com um erro de parse. E a quebra
    de linha vira <br/> para o PDF mostrar o mesmo que a tela, que usa
    white-space: pre-wrap.
    """
    return escape(valor or '').replace('\n', '<br/>')


def _preparar_foto_para_pdf(base64_texto, destino):
    """Grava a foto reduzida em `destino`. Devolve (largura, altura) ou None.

    Devolve None em vez de levantar: uma foto corrompida nao pode derrubar o
    relatorio inteiro — quem chama escreve uma linha no lugar dela.
    """
    try:
        bruto = base64.b64decode(base64_texto or '')
    except Exception:
        return None
    if not bruto:
        return None

    with PILImage.open(io.BytesIO(bruto)) as aberta:
        # Foto de celular costuma vir deitada com a rotacao so no EXIF.
        endireitada = ImageOps.exif_transpose(aberta)
        convertida = endireitada.convert('RGB')
        convertida.thumbnail((LADO_MAX_FOTO_PDF, LADO_MAX_FOTO_PDF), PILImage.LANCZOS)
        convertida.save(destino, 'JPEG', quality=QUALIDADE_FOTO_PDF, optimize=True)
        return convertida.size


def _ids_para_avisar_do_diario(obra, autor_id):
    """Quem recebe o aviso de que o diário do dia foi aberto.

    Espelha user_has_access_to_obra de propósito: master e administrador
    enxergam todas as obras, os demais só as que lhes foram liberadas. Se a
    regra de acesso mudar, o aviso tem que mudar junto — foi exatamente o
    descasamento entre "quem pode aprovar" e "quem é avisado" que deixou
    solicitação parada sem ninguém saber de nada (B-13).
    """
    ids = {u.id for u in User.query.filter(
        User.role.in_(('master', 'administrador'))).all()}
    ids.update(u.id for u in obra.usuarios_permitidos)
    ids.discard(autor_id)
    return sorted(ids)


def _avisar_diario_do_dia(entrada, autor):
    """Avisa a equipe no sino, no Telegram e no app (criar_notificacao espelha
    nos três). Best-effort: a entrada já está gravada, e nenhuma falha de
    aviso pode desfazer isso.
    """
    try:
        obra = db.session.get(Obra, entrada.obra_id)
        if not obra:
            return 0

        data_br = entrada.data.strftime('%d/%m/%Y') if entrada.data else ''
        titulo = f"Novo diário de obras — {obra.nome}"
        partes = [p for p in (data_br, (entrada.titulo or '').strip()) if p]
        mensagem = ' · '.join(partes)
        if autor and getattr(autor, 'username', None):
            mensagem = f"{mensagem} (por {autor.username})" if mensagem else f"Lançado por {autor.username}"

        destinatarios = _ids_para_avisar_do_diario(obra, autor.id if autor else None)
        for uid in destinatarios:
            criar_notificacao(
                usuario_destino_id=uid,
                tipo='diario_nova_entrada',
                titulo=titulo,
                mensagem=mensagem,
                obra_id=obra.id,
                item_id=entrada.id,
                item_type='diario',
                usuario_origem_id=autor.id if autor else None,
            )
        logger.info(
            f"--- [NOTIF] Diário de {data_br} na obra {obra.id}: "
            f"{len(destinatarios)} pessoa(s) avisada(s) ---")
        return len(destinatarios)
    except Exception as e:
        logger.warning(f"--- [NOTIF] Falha ao avisar do diário novo: {e} ---")
        return 0


@diario_bp.route('/obras/<int:obra_id>/diario', methods=['GET', 'OPTIONS'])
@jwt_required()
def listar_diario_obra(obra_id):
    """Lista todas as entradas do diário de uma obra"""
    if request.method == 'OPTIONS':
        return make_response(jsonify({"message": "OPTIONS request allowed"}), 200)
    try:
        current_user = get_current_user()
        if not user_has_access_to_obra(current_user, obra_id):
            return jsonify({"erro": "Acesso negado a esta obra"}), 403

        # defer no base64: a lista nunca devolve a foto (to_dict usa
        # include_base64=False), mas sem isto o SQLAlchemy puxava o texto
        # inteiro de cada imagem do banco so para jogar fora. Num dia com 18
        # fotos sao ~7 MB de texto por request, numa maquina de 512 MB.
        entradas = (
            DiarioObra.query
            .filter_by(obra_id=obra_id)
            .options(selectinload(DiarioObra.imagens).defer(DiarioImagem.arquivo_base64))
            .order_by(DiarioObra.data.desc())
            .all()
        )

        return jsonify({
            'entradas': [entrada.to_dict() for entrada in entradas]
        }), 200

    except Exception as e:
        error_details = traceback.format_exc()
        logger.error(f"--- [ERRO] GET /obras/{obra_id}/diario: {str(e)}\n{error_details} ---")
        return jsonify({"erro": "Erro interno no servidor"}), 500


def _atividade_planejada_valida(obra_id, valor):
    """Id de atividade do planejamento, so se for da mesma obra.

    Sem esta checagem o campo viraria um ponteiro para qualquer linha de
    qualquer obra, vindo direto do corpo da requisicao.
    """
    if valor in (None, ''):
        return None
    try:
        atividade_id = int(valor)
    except (TypeError, ValueError):
        return None
    existe = db.session.query(PlanejamentoAtividade.id).filter(
        PlanejamentoAtividade.id == atividade_id,
        PlanejamentoAtividade.obra_id == obra_id,
    ).first()
    return atividade_id if existe else None


@diario_bp.route('/obras/<int:obra_id>/diario/atividades-planejadas',
                 methods=['GET', 'OPTIONS'])
@jwt_required()
def listar_atividades_planejadas(obra_id):
    """Atividades do planejamento da obra para preencher o diario.

    Lista propria em vez de reusar GET /obras/<id>/planejamento/atividades
    porque aquela devolve apontamentos e restricoes de cada atividade — um
    payload grande para alimentar um campo de escolha. Aqui so saem as cinco
    colunas que o formulario mostra, direto do SELECT.
    """
    if request.method == 'OPTIONS':
        return make_response(jsonify({"message": "OPTIONS request allowed"}), 200)
    try:
        current_user = get_current_user()
        if not user_has_access_to_obra(current_user, obra_id):
            return jsonify({"erro": "Acesso negado a esta obra"}), 403

        linhas = (
            db.session.query(
                PlanejamentoAtividade.id,
                PlanejamentoAtividade.titulo,
                PlanejamentoAtividade.etapa_nome,
                PlanejamentoAtividade.responsavel,
                PlanejamentoAtividade.status,
            )
            .filter(PlanejamentoAtividade.obra_id == obra_id)
            .order_by(
                PlanejamentoAtividade.data_inicio.asc().nulls_last(),
                PlanejamentoAtividade.id.asc(),
            )
            .limit(300)
            .all()
        )
        return jsonify({'atividades': [
            {
                'id': linha.id,
                'titulo': linha.titulo,
                'etapa_nome': linha.etapa_nome,
                'responsavel': linha.responsavel,
                'status': linha.status,
            }
            for linha in linhas
        ]}), 200
    except Exception as e:
        logger.error(
            f"--- [ERRO] GET /obras/{obra_id}/diario/atividades-planejadas: {e} ---")
        return jsonify({"erro": "Erro interno no servidor"}), 500


@diario_bp.route('/obras/<int:obra_id>/diario', methods=['POST', 'OPTIONS'])
@jwt_required()
def criar_entrada_diario(obra_id):
    """Cria uma nova entrada no diário de obras"""
    if request.method == 'OPTIONS':
        return make_response(jsonify({"message": "OPTIONS request allowed"}), 200)
    try:
        current_user = get_current_user()
        if not user_has_access_to_obra(current_user, obra_id):
            return jsonify({"erro": "Acesso negado a esta obra"}), 403

        data = request.get_json()

        problema = _erro_de_titulo(data.get('titulo')) or _erro_de_descricao(data.get('descricao'))
        if problema:
            return _resposta_de_erro(problema)

        entrada = DiarioObra(
            obra_id=obra_id,
            data=datetime.strptime(data.get('data'), '%Y-%m-%d').date() if data.get('data') else datetime.utcnow().date(),
            titulo=_texto_limpo(data.get('titulo')),
            descricao=_texto_limpo(data.get('descricao')),
            clima=data.get('clima'),
            temperatura=data.get('temperatura'),
            equipe_presente=data.get('equipe_presente'),
            atividades_realizadas=data.get('atividades_realizadas'),
            responsavel=_texto_limpo(data.get('responsavel'))[:160] or None,
            planejamento_atividade_id=_atividade_planejada_valida(
                obra_id, data.get('planejamento_atividade_id')),
            materiais_utilizados=data.get('materiais_utilizados'),
            equipamentos_utilizados=data.get('equipamentos_utilizados'),
            observacoes=data.get('observacoes'),
            criado_por=int(get_jwt_identity())
        )

        db.session.add(entrada)
        db.session.flush()

        if 'imagens' in data and isinstance(data['imagens'], list):
            for idx, img_data in enumerate(data['imagens']):
                imagem = DiarioImagem(
                    diario_id=entrada.id,
                    arquivo_nome=img_data.get('nome', f'imagem_{idx+1}.jpg'),
                    arquivo_base64=img_data.get('base64', ''),
                    legenda=img_data.get('legenda', ''),
                    ordem=idx
                )
                db.session.add(imagem)

        db.session.commit()

        logger.info(f"--- [LOG] Entrada de diário criada: ID {entrada.id} na obra {obra_id} ---")

        # Um aviso por diário, não por atividade. O diário é do dia e as
        # atividades entram dentro dele: quem lança cinco atividades no dia 9
        # não pode disparar cinco notificações no celular de todo mundo. Avisa
        # quem abriu o dia; as atividades seguintes entram caladas.
        ja_havia = db.session.query(DiarioObra.id).filter(
            DiarioObra.obra_id == obra_id,
            DiarioObra.data == entrada.data,
            DiarioObra.id != entrada.id,
        ).first() is not None
        if not ja_havia:
            _avisar_diario_do_dia(entrada, current_user)

        return jsonify({
            'mensagem': 'Entrada criada com sucesso',
            'entrada': entrada.to_dict()
        }), 201

    except Exception as e:
        db.session.rollback()
        error_details = traceback.format_exc()
        logger.error(f"--- [ERRO] POST /obras/{obra_id}/diario: {str(e)}\n{error_details} ---")
        return jsonify({"erro": "Erro interno no servidor"}), 500


@diario_bp.route('/diario/<int:entrada_id>', methods=['GET', 'OPTIONS'])
@jwt_required()
def obter_entrada_diario(entrada_id):
    """Obtém uma entrada específica do diário"""
    if request.method == 'OPTIONS':
        return make_response(jsonify({"message": "OPTIONS request allowed"}), 200)
    try:
        entrada = db.session.get(DiarioObra, entrada_id)
        if not entrada:
            return jsonify({"erro": "Entrada não encontrada"}), 404

        current_user = get_current_user()
        if not user_has_access_to_obra(current_user, entrada.obra_id):
            return jsonify({"erro": "Acesso negado a esta obra"}), 403

        return jsonify(entrada.to_dict()), 200

    except Exception as e:
        error_details = traceback.format_exc()
        logger.error(f"--- [ERRO] GET /diario/{entrada_id}: {str(e)}\n{error_details} ---")
        return jsonify({"erro": "Erro interno no servidor"}), 500


@diario_bp.route('/diario/<int:entrada_id>', methods=['PUT', 'OPTIONS'])
@jwt_required()
def atualizar_entrada_diario(entrada_id):
    """Atualiza uma entrada do diário"""
    if request.method == 'OPTIONS':
        return make_response(jsonify({"message": "OPTIONS request allowed"}), 200)
    try:
        entrada = db.session.get(DiarioObra, entrada_id)
        if not entrada:
            return jsonify({"erro": "Entrada não encontrada"}), 404

        current_user = get_current_user()
        if not user_has_access_to_obra(current_user, entrada.obra_id):
            return jsonify({"erro": "Acesso negado a esta obra"}), 403

        data = request.get_json()

        # So valida o que veio no corpo: uma atualizacao parcial de uma
        # entrada antiga, feita antes desta regra existir, nao pode ser
        # recusada por um campo que a chamada nem toca.
        problema = None
        if 'titulo' in data:
            problema = _erro_de_titulo(data['titulo'])
        if not problema and 'descricao' in data:
            problema = _erro_de_descricao(data['descricao'])
        if problema:
            return _resposta_de_erro(problema)

        if 'data' in data:
            entrada.data = datetime.strptime(data['data'], '%Y-%m-%d').date()
        if 'titulo' in data:
            entrada.titulo = _texto_limpo(data['titulo'])
        if 'descricao' in data:
            entrada.descricao = _texto_limpo(data['descricao'])
        if 'responsavel' in data:
            entrada.responsavel = _texto_limpo(data['responsavel'])[:160] or None
        if 'planejamento_atividade_id' in data:
            entrada.planejamento_atividade_id = _atividade_planejada_valida(
                entrada.obra_id, data['planejamento_atividade_id'])
        if 'clima' in data:
            entrada.clima = data['clima']
        if 'temperatura' in data:
            entrada.temperatura = data['temperatura']
        if 'equipe_presente' in data:
            entrada.equipe_presente = data['equipe_presente']
        if 'atividades_realizadas' in data:
            entrada.atividades_realizadas = data['atividades_realizadas']
        if 'materiais_utilizados' in data:
            entrada.materiais_utilizados = data['materiais_utilizados']
        if 'equipamentos_utilizados' in data:
            entrada.equipamentos_utilizados = data['equipamentos_utilizados']
        if 'observacoes' in data:
            entrada.observacoes = data['observacoes']

        db.session.commit()

        logger.info(f"--- [LOG] Entrada {entrada_id} atualizada ---")
        return jsonify({
            'mensagem': 'Entrada atualizada com sucesso',
            'entrada': entrada.to_dict()
        }), 200

    except Exception as e:
        db.session.rollback()
        error_details = traceback.format_exc()
        logger.error(f"--- [ERRO] PUT /diario/{entrada_id}: {str(e)}\n{error_details} ---")
        return jsonify({"erro": "Erro interno no servidor"}), 500


@diario_bp.route('/diario/<int:entrada_id>', methods=['DELETE', 'OPTIONS'])
@jwt_required()
def deletar_entrada_diario(entrada_id):
    """Deleta uma entrada do diário"""
    if request.method == 'OPTIONS':
        return make_response(jsonify({"message": "OPTIONS request allowed"}), 200)
    try:
        entrada = db.session.get(DiarioObra, entrada_id)
        if not entrada:
            return jsonify({"erro": "Entrada não encontrada"}), 404

        current_user = get_current_user()
        if not user_has_access_to_obra(current_user, entrada.obra_id):
            return jsonify({"erro": "Acesso negado a esta obra"}), 403

        db.session.delete(entrada)
        db.session.commit()

        logger.info(f"--- [LOG] Entrada {entrada_id} deletada ---")
        return jsonify({'mensagem': 'Entrada deletada com sucesso'}), 200

    except Exception as e:
        db.session.rollback()
        error_details = traceback.format_exc()
        logger.error(f"--- [ERRO] DELETE /diario/{entrada_id}: {str(e)}\n{error_details} ---")
        return jsonify({"erro": "Erro interno no servidor"}), 500


@diario_bp.route('/diario/<int:entrada_id>/imagens', methods=['POST', 'OPTIONS'])
@jwt_required()
def adicionar_imagem_diario(entrada_id):
    """Adiciona uma imagem a uma entrada existente"""
    if request.method == 'OPTIONS':
        return make_response(jsonify({"message": "OPTIONS request allowed"}), 200)
    try:
        entrada = db.session.get(DiarioObra, entrada_id)
        if not entrada:
            return jsonify({"erro": "Entrada não encontrada"}), 404

        current_user = get_current_user()
        if not user_has_access_to_obra(current_user, entrada.obra_id):
            return jsonify({"erro": "Acesso negado a esta obra"}), 403

        data = request.get_json()

        max_ordem = db.session.query(func.max(DiarioImagem.ordem)).filter_by(diario_id=entrada_id).scalar() or -1

        imagem = DiarioImagem(
            diario_id=entrada_id,
            arquivo_nome=data.get('nome', 'imagem.jpg'),
            arquivo_base64=data.get('base64', ''),
            legenda=data.get('legenda', ''),
            ordem=max_ordem + 1
        )

        db.session.add(imagem)
        db.session.commit()

        logger.info(f"--- [LOG] Imagem adicionada à entrada {entrada_id} ---")
        return jsonify({
            'mensagem': 'Imagem adicionada com sucesso',
            'imagem': imagem.to_dict()
        }), 201

    except Exception as e:
        db.session.rollback()
        error_details = traceback.format_exc()
        logger.error(f"--- [ERRO] POST /diario/{entrada_id}/imagens: {str(e)}\n{error_details} ---")
        return jsonify({"erro": "Erro interno no servidor"}), 500


@diario_bp.route('/diario/imagens/<int:imagem_id>', methods=['GET', 'OPTIONS'])
@jwt_required()
def get_imagem_diario(imagem_id):
    """Busca uma imagem do diario com base64"""
    if request.method == 'OPTIONS':
        return make_response(jsonify({"message": "OPTIONS request allowed"}), 200)
    try:
        imagem = db.session.get(DiarioImagem, imagem_id)
        if not imagem:
            return jsonify({"erro": "Imagem nao encontrada"}), 404

        entrada = db.session.get(DiarioObra, imagem.diario_id)
        current_user = get_current_user()
        if not user_has_access_to_obra(current_user, entrada.obra_id):
            return jsonify({"erro": "Acesso negado a esta obra"}), 403

        return jsonify(imagem.to_dict_full()), 200

    except Exception as e:
        error_details = traceback.format_exc()
        logger.error(f"--- [ERRO] GET /diario/imagens/{imagem_id}: {str(e)}\n{error_details} ---")
        return jsonify({"erro": "Erro interno no servidor"}), 500


@diario_bp.route('/diario/imagens/<int:imagem_id>', methods=['DELETE', 'OPTIONS'])
@jwt_required()
def deletar_imagem_diario(imagem_id):
    """Deleta uma imagem do diário"""
    if request.method == 'OPTIONS':
        return make_response(jsonify({"message": "OPTIONS request allowed"}), 200)
    try:
        imagem = db.session.get(DiarioImagem, imagem_id)
        if not imagem:
            return jsonify({"erro": "Imagem não encontrada"}), 404

        entrada = db.session.get(DiarioObra, imagem.diario_id)
        current_user = get_current_user()
        if not user_has_access_to_obra(current_user, entrada.obra_id):
            return jsonify({"erro": "Acesso negado a esta obra"}), 403

        db.session.delete(imagem)
        db.session.commit()

        logger.info(f"--- [LOG] Imagem {imagem_id} deletada ---")
        return jsonify({'mensagem': 'Imagem deletada com sucesso'}), 200

    except Exception as e:
        db.session.rollback()
        error_details = traceback.format_exc()
        logger.error(f"--- [ERRO] DELETE /diario/imagens/{imagem_id}: {str(e)}\n{error_details} ---")
        return jsonify({"erro": "Erro interno no servidor"}), 500


@diario_bp.route('/obras/<int:obra_id>/diario/relatorio', methods=['GET', 'OPTIONS'])
@jwt_required()
def gerar_relatorio_diario(obra_id):
    """Gera relatório PDF do diário de obras"""
    if request.method == 'OPTIONS':
        return make_response(jsonify({"message": "OPTIONS request allowed"}), 200)
    temp_fotos = None
    try:
        current_user = get_current_user()
        if not user_has_access_to_obra(current_user, obra_id):
            return jsonify({"erro": "Acesso negado a esta obra"}), 403

        obra = db.session.get(Obra, obra_id)
        if not obra:
            return jsonify({"erro": "Obra não encontrada"}), 404

        data_inicio = request.args.get('data_inicio')
        data_fim = request.args.get('data_fim')

        query = DiarioObra.query.filter_by(obra_id=obra_id)

        if data_inicio:
            query = query.filter(DiarioObra.data >= datetime.strptime(data_inicio, '%Y-%m-%d').date())
        if data_fim:
            query = query.filter(DiarioObra.data <= datetime.strptime(data_fim, '%Y-%m-%d').date())

        entradas = (
            query
            .options(selectinload(DiarioObra.imagens).defer(DiarioImagem.arquivo_base64))
            .order_by(DiarioObra.data.asc(), DiarioObra.id.asc())
            .all()
        )

        # Cada foto e lida do banco, reduzida e gravada aqui, uma de cada vez.
        # O diretorio inteiro some no finally, inclusive se o build falhar.
        temp_fotos = tempfile.mkdtemp(prefix='diario_pdf_')
        fotos_no_pdf = 0
        fotos_omitidas = 0

        buffer = io.BytesIO()
        doc = SimpleDocTemplate(buffer, pagesize=A4, rightMargin=2*cm, leftMargin=2*cm, topMargin=2*cm, bottomMargin=2*cm)

        story = []
        styles = getSampleStyleSheet()

        titulo = Paragraph(f"<b>Diário de Obras - {_texto_pdf(obra.nome)}</b>", styles['Title'])
        story.append(titulo)
        story.append(Spacer(1, 0.5*cm))

        info_data = [
            ['Relatório gerado em:', datetime.now().strftime('%d/%m/%Y %H:%M')],
            ['Obra:', obra.nome],
            ['Cliente:', obra.cliente or 'N/A'],
        ]

        if data_inicio or data_fim:
            periodo = f"{data_inicio or 'Início'} até {data_fim or 'Hoje'}"
            info_data.append(['Período:', periodo])

        info_table = Table(info_data, colWidths=[5*cm, 12*cm])
        info_table.setStyle(TableStyle([
            ('BACKGROUND', (0, 0), (0, -1), colors.HexColor('#e2e8f0')),
            ('GRID', (0, 0), (-1, -1), 0.5, colors.grey),
            ('FONTNAME', (0, 0), (0, -1), 'Helvetica-Bold'),
            ('FONTSIZE', (0, 0), (-1, -1), 10),
            ('PADDING', (0, 0), (-1, -1), 8),
        ]))

        story.append(info_table)
        story.append(Spacer(1, 1*cm))

        # O diario e do dia; as atividades ficam dentro dele. Antes o laco era
        # por entrada e cada atividade reimprimia a data, o clima, a descricao
        # e a equipe — um dia com cinco atividades saia com o mesmo paragrafo
        # cinco vezes. Agora o cabecalho do dia sai uma vez e as atividades
        # vem embaixo.
        dias = []
        for entrada in entradas:
            if not dias or dias[-1][0] != entrada.data:
                dias.append((entrada.data, []))
            dias[-1][1].append(entrada)

        for data_dia, atividades_do_dia in dias:
            mostrados = set()
            cabecalho = atividades_do_dia[0]
            plural = 's' if len(atividades_do_dia) > 1 else ''
            story.append(Paragraph(
                f"<b>{data_dia.strftime('%d/%m/%Y')}</b> — "
                f"{len(atividades_do_dia)} atividade{plural}",
                styles['Heading2']))
            _linha_do_clima(story, styles, mostrados, cabecalho)
            _bloco_do_dia(story, styles, mostrados, 'Descrição', cabecalho.descricao)
            _bloco_do_dia(story, styles, mostrados, 'Equipe Presente', cabecalho.equipe_presente)
            _bloco_do_dia(story, styles, mostrados, 'Equipamentos Utilizados',
                          cabecalho.equipamentos_utilizados)

            for entrada in atividades_do_dia:
                story.append(Paragraph(_texto_pdf(entrada.titulo), styles['Heading3']))
                if entrada.responsavel:
                    story.append(Paragraph(
                        f"<b>Responsável:</b> {_texto_pdf(entrada.responsavel)}",
                        styles['Normal']))
                    story.append(Spacer(1, 0.2*cm))

                _linha_do_clima(story, styles, mostrados, entrada)
                _bloco_do_dia(story, styles, mostrados, 'Descrição', entrada.descricao)
                _bloco_do_dia(story, styles, mostrados, 'Equipe Presente', entrada.equipe_presente)
                _bloco_do_dia(story, styles, mostrados, 'Equipamentos Utilizados',
                              entrada.equipamentos_utilizados)

                if entrada.atividades_realizadas:
                    story.append(Paragraph("<b>Atividades Realizadas:</b>", styles['Normal']))
                    story.append(Paragraph(_texto_pdf(entrada.atividades_realizadas), styles['Normal']))
                    story.append(Spacer(1, 0.3*cm))

                if entrada.materiais_utilizados:
                    story.append(Paragraph("<b>Materiais Utilizados:</b>", styles['Normal']))
                    story.append(Paragraph(_texto_pdf(entrada.materiais_utilizados), styles['Normal']))
                    story.append(Spacer(1, 0.3*cm))

                if entrada.observacoes:
                    story.append(Paragraph("<b>Observações:</b>", styles['Normal']))
                    story.append(Paragraph(_texto_pdf(entrada.observacoes), styles['Normal']))
                    story.append(Spacer(1, 0.3*cm))

                anexos = sorted(entrada.imagens, key=lambda i: (i.ordem or 0, i.id))
                if anexos:
                    story.append(Paragraph(f"<b>Imagens:</b> {len(anexos)} foto(s)", styles['Normal']))
                    story.append(Spacer(1, 0.3*cm))

                    for img_obj in anexos:
                        nome = img_obj.arquivo_nome or 'anexo'
                        # A legenda e o comentario que a pessoa escreveu na foto;
                        # o nome do arquivo so entra quando nao ha comentario.
                        rotulo = (img_obj.legenda or '').strip() or nome

                        if nome.lower().endswith('.pdf'):
                            story.append(Paragraph(
                                f"<i>Anexo em PDF: {_texto_pdf(rotulo)}</i>", styles['Normal']))
                            story.append(Spacer(1, 0.3*cm))
                            continue

                        if fotos_no_pdf >= MAX_FOTOS_PDF:
                            fotos_omitidas += 1
                            continue

                        try:
                            # Uma foto por vez: o base64 e buscado agora, usado e
                            # descartado, em vez de ficarem todos vivos na sessao.
                            base64_texto = db.session.query(
                                DiarioImagem.arquivo_base64
                            ).filter(DiarioImagem.id == img_obj.id).scalar()

                            caminho = os.path.join(temp_fotos, f"{img_obj.id}.jpg")
                            tamanho = _preparar_foto_para_pdf(base64_texto, caminho)
                            if not tamanho:
                                raise ValueError('arquivo vazio ou ilegivel')
                            largura_px, altura_px = tamanho

                            # lazy=2: o reportlab abre o arquivo so para desenhar a
                            # pagina e fecha em seguida. E o que mantem a memoria
                            # plana por mais fotos que o diario tenha.
                            img = Image(caminho, lazy=2)

                            max_width = 15 * cm
                            max_height = 12 * cm

                            aspect = altura_px / largura_px
                            img.drawWidth = min(largura_px, max_width)
                            img.drawHeight = img.drawWidth * aspect
                            if img.drawHeight > max_height:
                                img.drawHeight = max_height
                                img.drawWidth = max_height / aspect

                            story.append(img)
                            story.append(Paragraph(f"<i>{_texto_pdf(rotulo)}</i>", styles['Normal']))
                            story.append(Spacer(1, 0.3*cm))
                            fotos_no_pdf += 1

                        except Exception as img_error:
                            logger.exception(f"--- [ERRO] Erro ao processar imagem {img_obj.id}: {str(img_error)} ---")
                            story.append(Paragraph(f"<i>[Erro ao carregar imagem: {_texto_pdf(nome)}]</i>", styles['Normal']))
                            story.append(Spacer(1, 0.3*cm))

                story.append(Spacer(1, 0.4*cm))

            story.append(Paragraph("_" * 100, styles['Normal']))
            story.append(Spacer(1, 0.5*cm))

        if fotos_omitidas:
            story.append(Paragraph(
                f"<b>Atenção:</b> este relatório mostra as primeiras "
                f"{MAX_FOTOS_PDF} fotos. Outras {fotos_omitidas} ficaram de "
                f"fora. Gere o PDF por data para ver todas.", styles['Normal']))

        doc.build(story)
        buffer.seek(0)

        logger.info(
            f"--- [LOG] Relatório do diário gerado para obra {obra_id}: "
            f"{len(entradas)} entrada(s), {fotos_no_pdf} foto(s), "
            f"{fotos_omitidas} omitida(s) ---")

        return send_file(
            buffer,
            mimetype='application/pdf',
            as_attachment=True,
            download_name=f'diario_obra_{obra.nome}_{datetime.now().strftime("%Y%m%d")}.pdf'
        )

    except Exception as e:
        error_details = traceback.format_exc()
        logger.error(f"--- [ERRO] GET /obras/{obra_id}/diario/relatorio: {str(e)}\n{error_details} ---")
        return jsonify({"erro": "Erro interno no servidor"}), 500
    finally:
        # As fotos reduzidas nao servem para mais nada depois do build. Sem
        # isto o disco da maquina enche sozinho a cada relatorio.
        if temp_fotos:
            shutil.rmtree(temp_fotos, ignore_errors=True)
