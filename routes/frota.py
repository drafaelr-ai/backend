"""Blueprint do módulo Frota — veículos, movimentações (alocação obra/imóvel),
condutores, documentos, manutenções, abastecimentos e multas. Todas as rotas
exigem JWT.

Abastecimento tem duas vias: o lançamento manual (POST /abastecimentos) e o
link do motorista — a compradora gera uma autorização aqui e o motorista
preenche km/litros/comprovante na rota pública (routes/abastecimento_publico.py),
que é quem cria o abastecimento no fim.

Alocação: denormalizada em frota_veiculo (local_tipo/obra_id/imovel_id/imovel_nome);
toda mudança passa por POST /veiculos/<id>/movimentacoes, que grava o histórico e
atualiza o veículo na MESMA transação. Imóvel é referência fraca ao banco admin
(snapshot de nome); a lista vem de /frota/imoveis-admin.

Visibilidade: master/administrador veem tudo. Usuário comum vê veículos sem obra
(em imóvel do patrimônio ou sem local) e veículos de suas obras permitidas.
Erros de validação são SEMPRE 400 — nunca 422 (fetchWithAuth desloga em 401/422).
"""
import re
import secrets
import logging
import os
import time
from calendar import monthrange
from datetime import datetime, date, timedelta

from flask import Blueprint, jsonify, request
from flask_jwt_extended import jwt_required, verify_jwt_in_request
from sqlalchemy import or_
from sqlalchemy.exc import IntegrityError

from extensions import db
from models.frota_condutor import FrotaCondutor
from models.frota_veiculo import FrotaVeiculo
from models.frota_movimentacao import FrotaMovimentacao
from models.frota_documento import FrotaDocumento
from models.frota_manutencao import FrotaManutencao
from models.frota_posto_combustivel import FrotaPostoCombustivel
from models.frota_posto_recarga import FrotaPostoRecarga
from models.frota_abastecimento import FrotaAbastecimento
from models.frota_abastecimento_solicitacao import FrotaAbastecimentoSolicitacao
from models.frota_multa import FrotaMulta
from models.frota_efrotas_evento import FrotaEFrotasEvento
from models.frota_efrotas_sincronizacao import FrotaEFrotasSincronizacao
from models.funcionario import Funcionario
from models.obra import Obra
from models.user import User
from services import storage_service, admin_read_service
from services import abastecimento_service, posto_combustivel_service
from services.efrotas_import_service import processar_evento_efrotas
from services.efrotas_service import (
    EFrotasConfiguracaoErro,
    EFrotasConsultaErro,
    consultar_infracoes_por_placa,
    status_consulta_efrotas,
)
from services import get_current_user, user_has_access_to_obra, user_tem_modulo
from services.numero_br import para_numero

logger = logging.getLogger(__name__)

frota_bp = Blueprint('frota', __name__, url_prefix='/frota')


@frota_bp.before_request
def _gate_modulo_frota():
    """Acesso ao módulo Frota exige o módulo liberado (master sempre passa)."""
    if request.method == 'OPTIONS':
        return None
    verify_jwt_in_request()
    if not user_tem_modulo(get_current_user(), 'frota'):
        return jsonify({"erro": "Acesso negado: você não tem permissão para o módulo Frota."}), 403

BUCKET_FROTA = 'frota-arquivos'

_VEICULO_TIPOS = {'carro', 'caminhonete', 'caminhao', 'moto', 'maquina', 'outro'}
_VEICULO_STATUS = {'ativo', 'em_manutencao', 'vendido', 'inativo'}
_DOC_TIPOS = {'crlv', 'seguro', 'ipva', 'licenciamento', 'outro'}
_DOC_LIMITE_BYTES = 10 * 1024 * 1024
_DOC_FORMATOS = {
    '.pdf': 'application/pdf', '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg',
    '.png': 'image/png', '.webp': 'image/webp', '.heic': 'image/heic', '.heif': 'image/heif',
}
_MANUT_TIPOS = {'preventiva', 'corretiva'}
_MULTA_STATUS = {'pendente', 'paga', 'contestada'}
_DESTINO_TIPOS = {'obra', 'imovel', 'sem_local'}
_EFROTAS_MAX_DIAS_POR_SINCRONIZACAO = 366
_EFROTAS_MAX_VEICULOS_POR_SINCRONIZACAO = 5


# ---------------------------------------------------------------- helpers

def _parse_date(valor):
    """Aceita 'YYYY-MM-DD' (ou ISO com hora) → date; None se vazio/ inválido."""
    if not valor:
        return None
    if isinstance(valor, date):
        return valor
    try:
        return datetime.fromisoformat(str(valor)[:10]).date()
    except Exception:
        return None


def _to_num(valor):
    """Converte número ou string BR ('2.640,00', '1.250') em float.

    Delega para services.numero_br: a regra do milhar vive num lugar só,
    com teste próprio. Antes cada rota tinha sua cópia, e todas liam
    '1.250' como 1.25.
    """
    return para_numero(valor)


def _to_int(valor):
    if valor is None or valor == '':
        return None
    try:
        return int(valor)
    except (TypeError, ValueError):
        return None


def _to_bool(valor):
    """Converte flags JSON/form sem considerar a string 'false' como verdade."""
    if isinstance(valor, str):
        return valor.strip().lower() in {'1', 'true', 'sim', 'yes'}
    return bool(valor)


def _eh_gestor(user):
    return bool(user and user.role in ('master', 'administrador'))


def _janelas_anuais(data_inicio, data_fim):
    """O e-Frotas limita a consulta por placa a uma janela anual."""
    inicio = data_inicio
    while inicio <= data_fim:
        fim = min(inicio + timedelta(days=365), data_fim)
        yield inicio, fim
        inicio = fim + timedelta(days=1)


def _obra_ids_permitidos(user):
    """None = sem restrição (master/administrador, vê tudo). Lista = só essas
    obras (usuário comum); lista vazia = nenhuma obra liberada."""
    if user and user.role in ('master', 'administrador'):
        return None
    return [o.id for o in user.obras_permitidas] if user else []


def _filtro_visibilidade(query, coluna_obra_id, user):
    """Frota é gestão centralizada: usuário comum vê registros sem obra (imóvel
    do patrimônio ou sem local) e os de suas obras permitidas."""
    obra_ids = _obra_ids_permitidos(user)
    if obra_ids is None:
        return query
    return query.filter(or_(coluna_obra_id.is_(None), coluna_obra_id.in_(obra_ids)))


def _veiculo_visivel(veiculo, user):
    obra_ids = _obra_ids_permitidos(user)
    return obra_ids is None or veiculo.obra_id is None or veiculo.obra_id in obra_ids


def _condutor_visivel(condutor, user):
    """Condutor não tem obra_id próprio — herda visibilidade do veículo ao qual
    está atribuído atualmente (mesma regra de _veiculo_visivel). Sem veículo
    atribuído = visível pra todo mundo (mesmo padrão de veículo sem local)."""
    obra_ids = _obra_ids_permitidos(user)
    if obra_ids is None:
        return True
    veiculo_atual = (FrotaVeiculo.query
                      .filter(FrotaVeiculo.condutor_atual_id == condutor.id,
                              FrotaVeiculo.status != 'inativo')
                      .first())
    if not veiculo_atual:
        return True
    return veiculo_atual.obra_id is None or veiculo_atual.obra_id in obra_ids


def _normalizar_placa(placa):
    """Uppercase, só letras/dígitos (aceita formato antigo e Mercosul)."""
    return re.sub(r'[^A-Z0-9]', '', str(placa or '').upper())


def _placa_em_uso(placa, ignorar_id=None):
    """Checagem de unicidade em nível de aplicação (o índice único no banco
    fica como backstop de corrida — IntegrityError também vira 400)."""
    query = FrotaVeiculo.query.filter(db.func.upper(FrotaVeiculo.placa) == placa)
    if ignorar_id:
        query = query.filter(FrotaVeiculo.id != ignorar_id)
    return query.first() is not None


def _dados_e_arquivo():
    """Suporta JSON e multipart/form-data (campo 'arquivo' opcional)."""
    if request.files:
        return request.form, (request.files.get('arquivo') or request.files.get('file'))
    if request.content_type and 'multipart/form-data' in request.content_type:
        return request.form, None
    return (request.get_json(silent=True) or {}), None


def _upload_best_effort(arquivo, pasta):
    """Upload que nunca bloqueia o save: retorna (path|None, falhou: bool)."""
    if not arquivo:
        return None, False
    try:
        return storage_service.upload_arquivo(arquivo, pasta, bucket=BUCKET_FROTA), False
    except Exception as e:
        logger.exception("Frota: upload falhou (segue sem arquivo): %s", e)
        return None, True


def _resolver_destino(dados, user):
    """Valida o destino de alocação (obra | imovel | sem_local).

    Retorna (destino: dict, erro: (response, status) | None). `destino` traz
    local_tipo/obra_id/imovel_id/nome já prontos para gravar."""
    destino_tipo = (dados.get('destino_tipo') or dados.get('local_tipo') or '').strip()
    if destino_tipo not in _DESTINO_TIPOS:
        return None, (jsonify({"erro": f"destino_tipo inválido (use {sorted(_DESTINO_TIPOS)})"}), 400)

    if destino_tipo == 'obra':
        obra_id = _to_int(dados.get('obra_id'))
        if not obra_id:
            return None, (jsonify({"erro": "obra_id é obrigatório para destino obra"}), 400)
        obra = db.session.get(Obra, obra_id)
        if not obra:
            return None, (jsonify({"erro": "Obra não encontrada"}), 400)
        if not user_has_access_to_obra(user, obra_id):
            return None, (jsonify({"erro": "Acesso negado a esta obra"}), 403)
        return {'local_tipo': 'obra', 'obra_id': obra_id, 'imovel_id': None,
                'imovel_nome': None, 'nome': obra.nome}, None

    if destino_tipo == 'imovel':
        imovel_id = _to_int(dados.get('imovel_id'))
        imovel_nome = (dados.get('imovel_nome') or '').strip() or None
        if not imovel_id:
            return None, (jsonify({"erro": "imovel_id é obrigatório para destino imovel"}), 400)
        return {'local_tipo': 'imovel', 'obra_id': None, 'imovel_id': imovel_id,
                'imovel_nome': imovel_nome, 'nome': imovel_nome}, None

    return {'local_tipo': None, 'obra_id': None, 'imovel_id': None,
            'imovel_nome': None, 'nome': None}, None


def _aplicar_destino(veiculo, destino):
    veiculo.local_tipo = destino['local_tipo']
    veiculo.obra_id = destino['obra_id']
    veiculo.imovel_id = destino['imovel_id']
    veiculo.imovel_nome = destino['imovel_nome']


def _snapshot_local(veiculo):
    """Snapshot do local atual do veículo p/ custos (manutenção/abastecimento).
    Mora no service porque a rota pública do motorista também precisa dele."""
    return abastecimento_service.snapshot_local(veiculo)


def _competencia_range(competencia):
    """'YYYY-MM' → (primeiro_dia, ultimo_dia). Levanta ValueError se inválida."""
    ano, mes = int(competencia[:4]), int(competencia[5:7])
    return date(ano, mes, 1), date(ano, mes, monthrange(ano, mes)[1])


# ---------------------------------------------------------------- veículos

@frota_bp.route('/veiculos', methods=['GET'])
@jwt_required()
def listar_veiculos():
    try:
        user = get_current_user()
        query = _filtro_visibilidade(FrotaVeiculo.query, FrotaVeiculo.obra_id, user)

        status = request.args.get('status')
        if status:
            query = query.filter(FrotaVeiculo.status == status)
        tipo = request.args.get('tipo')
        if tipo:
            query = query.filter(FrotaVeiculo.tipo == tipo)
        local_tipo = request.args.get('local_tipo')
        if local_tipo == 'sem_local':
            query = query.filter(FrotaVeiculo.local_tipo.is_(None))
        elif local_tipo:
            query = query.filter(FrotaVeiculo.local_tipo == local_tipo)
        obra_id = request.args.get('obra_id')
        if obra_id:
            query = query.filter(FrotaVeiculo.obra_id == _to_int(obra_id))
        q = (request.args.get('q') or '').strip()
        if q:
            like = f'%{q}%'
            query = query.filter(or_(
                FrotaVeiculo.placa.ilike(f'%{_normalizar_placa(q)}%'),
                FrotaVeiculo.modelo.ilike(like),
                FrotaVeiculo.marca.ilike(like),
            ))

        veiculos = query.order_by(FrotaVeiculo.placa).all()
        return jsonify([v.to_dict() for v in veiculos]), 200
    except Exception as e:
        logger.exception("Erro em GET /frota/veiculos")
        return jsonify({"erro": "Erro ao listar veículos"}), 500


@frota_bp.route('/veiculos', methods=['POST'])
@jwt_required()
def criar_veiculo():
    try:
        user = get_current_user()
        dados, _ = _dados_e_arquivo()

        placa = _normalizar_placa(dados.get('placa'))
        modelo = (dados.get('modelo') or '').strip()
        if not placa or not modelo:
            return jsonify({"erro": "placa e modelo são obrigatórios"}), 400
        if _placa_em_uso(placa):
            return jsonify({"erro": "Placa já cadastrada"}), 400
        tipo = (dados.get('tipo') or 'carro').strip()
        if tipo not in _VEICULO_TIPOS:
            return jsonify({"erro": f"tipo inválido (use {sorted(_VEICULO_TIPOS)})"}), 400

        veiculo = FrotaVeiculo(
            placa=placa,
            renavam=(dados.get('renavam') or '').strip() or None,
            chassi=(dados.get('chassi') or '').strip() or None,
            marca=(dados.get('marca') or '').strip() or None,
            modelo=modelo,
            ano_fabricacao=_to_int(dados.get('ano_fabricacao')),
            ano_modelo=_to_int(dados.get('ano_modelo')),
            tipo=tipo,
            cor=(dados.get('cor') or '').strip() or None,
            combustivel=(dados.get('combustivel') or '').strip() or None,
            km_atual=_to_int(dados.get('km_atual')),
            observacao=(dados.get('observacao') or '').strip() or None,
        )

        # Local inicial opcional — grava também a 1ª movimentação.
        movimentacao = None
        if dados.get('destino_tipo') or dados.get('local_tipo'):
            destino, erro = _resolver_destino(dados, user)
            if erro:
                return erro
            _aplicar_destino(veiculo, destino)
            if destino['local_tipo']:
                movimentacao = FrotaMovimentacao(
                    destino_tipo=destino['local_tipo'],
                    obra_id=destino['obra_id'],
                    imovel_id=destino['imovel_id'],
                    destino_nome=destino['nome'],
                    data_movimentacao=_parse_date(dados.get('data_movimentacao')) or date.today(),
                    observacao='Alocação inicial',
                )

        db.session.add(veiculo)
        db.session.flush()
        if movimentacao:
            movimentacao.veiculo_id = veiculo.id
            db.session.add(movimentacao)
        db.session.commit()
        return jsonify(veiculo.to_dict()), 201
    except IntegrityError:
        db.session.rollback()
        return jsonify({"erro": "Placa já cadastrada"}), 400
    except Exception as e:
        db.session.rollback()
        logger.exception("Erro em POST /frota/veiculos")
        return jsonify({"erro": "Erro ao criar veículo"}), 500


@frota_bp.route('/veiculos/<int:veiculo_id>', methods=['GET'])
@jwt_required()
def obter_veiculo(veiculo_id):
    try:
        veiculo = db.session.get(FrotaVeiculo, veiculo_id)
        if not veiculo:
            return jsonify({"erro": "Veículo não encontrado"}), 404
        if not _veiculo_visivel(veiculo, get_current_user()):
            return jsonify({"erro": "Acesso negado a esta obra"}), 403
        return jsonify(veiculo.to_dict()), 200
    except Exception as e:
        logger.exception("Erro em GET /frota/veiculos/<id>")
        return jsonify({"erro": "Erro ao obter veículo"}), 500


@frota_bp.route('/veiculos/<int:veiculo_id>', methods=['PUT'])
@jwt_required()
def editar_veiculo(veiculo_id):
    """Edita dados cadastrais. NÃO altera alocação (use /movimentacoes)."""
    try:
        veiculo = db.session.get(FrotaVeiculo, veiculo_id)
        if not veiculo:
            return jsonify({"erro": "Veículo não encontrado"}), 404
        if not _veiculo_visivel(veiculo, get_current_user()):
            return jsonify({"erro": "Acesso negado a esta obra"}), 403

        dados, _ = _dados_e_arquivo()
        if 'placa' in dados:
            placa = _normalizar_placa(dados.get('placa'))
            if not placa:
                return jsonify({"erro": "placa não pode ficar vazia"}), 400
            if _placa_em_uso(placa, ignorar_id=veiculo.id):
                return jsonify({"erro": "Placa já cadastrada"}), 400
            veiculo.placa = placa
        if 'modelo' in dados:
            modelo = (dados.get('modelo') or '').strip()
            if not modelo:
                return jsonify({"erro": "modelo não pode ficar vazio"}), 400
            veiculo.modelo = modelo
        if 'tipo' in dados:
            tipo = (dados.get('tipo') or '').strip()
            if tipo not in _VEICULO_TIPOS:
                return jsonify({"erro": f"tipo inválido (use {sorted(_VEICULO_TIPOS)})"}), 400
            veiculo.tipo = tipo
        if 'status' in dados:
            status = (dados.get('status') or '').strip()
            if status not in _VEICULO_STATUS:
                return jsonify({"erro": f"status inválido (use {sorted(_VEICULO_STATUS)})"}), 400
            veiculo.status = status
            if status == 'inativo':
                veiculo.condutor_atual_id = None
        for campo in ('renavam', 'chassi', 'marca', 'cor', 'combustivel', 'observacao'):
            if campo in dados:
                setattr(veiculo, campo, (dados.get(campo) or '').strip() or None)
        for campo in ('ano_fabricacao', 'ano_modelo', 'km_atual'):
            if campo in dados:
                setattr(veiculo, campo, _to_int(dados.get(campo)))

        db.session.commit()
        return jsonify(veiculo.to_dict()), 200
    except IntegrityError:
        db.session.rollback()
        return jsonify({"erro": "Placa já cadastrada"}), 400
    except Exception as e:
        db.session.rollback()
        logger.exception("Erro em PUT /frota/veiculos/<id>")
        return jsonify({"erro": "Erro ao editar veículo"}), 500


@frota_bp.route('/veiculos/<int:veiculo_id>', methods=['DELETE'])
@jwt_required()
def remover_veiculo(veiculo_id):
    """Soft delete (status='inativo') — preserva histórico de custos."""
    try:
        veiculo = db.session.get(FrotaVeiculo, veiculo_id)
        if not veiculo:
            return jsonify({"erro": "Veículo não encontrado"}), 404
        if not _veiculo_visivel(veiculo, get_current_user()):
            return jsonify({"erro": "Acesso negado a esta obra"}), 403
        veiculo.status = 'inativo'
        veiculo.condutor_atual_id = None
        db.session.commit()
        return jsonify({"ok": True}), 200
    except Exception as e:
        db.session.rollback()
        logger.exception("Erro em DELETE /frota/veiculos/<id>")
        return jsonify({"erro": "Erro ao remover veículo"}), 500


@frota_bp.route('/veiculos/<int:veiculo_id>/condutor', methods=['PATCH'])
@jwt_required()
def atribuir_condutor(veiculo_id):
    try:
        veiculo = (FrotaVeiculo.query
                   .filter(FrotaVeiculo.id == veiculo_id)
                   .with_for_update()
                   .first())
        if not veiculo:
            return jsonify({"erro": "Veículo não encontrado"}), 404
        if not _veiculo_visivel(veiculo, get_current_user()):
            return jsonify({"erro": "Acesso negado a esta obra"}), 403
        if veiculo.status == 'inativo':
            return jsonify({"erro": "Não é possível atribuir condutor a veículo inativo."}), 400

        dados = request.get_json(silent=True) or {}
        condutor_id = _to_int(dados.get('condutor_id'))
        if dados.get('condutor_id') and not condutor_id:
            return jsonify({"erro": "condutor_id inválido"}), 400
        # Só transferência pede confirmação: tirar o condutor do veículo
        # (condutor_id nulo) não tem para quem transferir e não toma o veículo
        # de ninguém. Exigir a flag aí travava a remoção com 409 — quem quiser
        # um "tem certeza?" na remoção faz isso na tela, que já faz.
        if (condutor_id
                and veiculo.condutor_atual_id
                and veiculo.condutor_atual_id != condutor_id
                and not _to_bool(dados.get('transferir_veiculo'))):
            nome_atual = veiculo.condutor_atual.nome if veiculo.condutor_atual else 'outro condutor'
            return jsonify({
                "erro": f"Este veículo já está atribuído a {nome_atual}. "
                        "Confirme a alteração para continuar."
            }), 409
        if condutor_id:
            condutor = db.session.get(FrotaCondutor, condutor_id)
            if not condutor:
                return jsonify({"erro": "Condutor não encontrado"}), 400
            if condutor.status != 'ativo':
                return jsonify({"erro": "Condutor está inativo"}), 400
            outro_veiculo = (FrotaVeiculo.query
                              .filter(FrotaVeiculo.condutor_atual_id == condutor_id,
                                      FrotaVeiculo.id != veiculo.id,
                                      FrotaVeiculo.status != 'inativo')
                              .with_for_update()
                              .first())
            if outro_veiculo:
                return jsonify({
                    "erro": f"Condutor já está atribuído ao veículo {outro_veiculo.placa}. "
                            "Faça a troca pelo cadastro do condutor."
                }), 400
        veiculo.condutor_atual_id = condutor_id
        db.session.commit()
        return jsonify(veiculo.to_dict()), 200
    except IntegrityError:
        db.session.rollback()
        return jsonify({"erro": "O condutor acabou de ser atribuído a outro veículo. Atualize a tela e tente novamente."}), 409
    except Exception as e:
        db.session.rollback()
        logger.exception("Erro em PATCH /frota/veiculos/<id>/condutor")
        return jsonify({"erro": "Erro ao atribuir condutor"}), 500


# ---------------------------------------------------------------- movimentações

@frota_bp.route('/veiculos/<int:veiculo_id>/movimentacoes', methods=['GET'])
@jwt_required()
def listar_movimentacoes(veiculo_id):
    try:
        veiculo = db.session.get(FrotaVeiculo, veiculo_id)
        if not veiculo:
            return jsonify({"erro": "Veículo não encontrado"}), 404
        if not _veiculo_visivel(veiculo, get_current_user()):
            return jsonify({"erro": "Acesso negado a esta obra"}), 403
        movs = (FrotaMovimentacao.query
                .filter_by(veiculo_id=veiculo_id)
                .order_by(FrotaMovimentacao.data_movimentacao.desc(),
                          FrotaMovimentacao.id.desc())
                .all())
        return jsonify([m.to_dict() for m in movs]), 200
    except Exception as e:
        logger.exception("Erro em GET /frota/veiculos/<id>/movimentacoes")
        return jsonify({"erro": "Erro ao listar movimentações"}), 500


@frota_bp.route('/veiculos/<int:veiculo_id>/movimentacoes', methods=['POST'])
@jwt_required()
def criar_movimentacao(veiculo_id):
    """Move o veículo: grava histórico + atualiza denormalizado, 1 transação."""
    try:
        user = get_current_user()
        veiculo = db.session.get(FrotaVeiculo, veiculo_id)
        if not veiculo:
            return jsonify({"erro": "Veículo não encontrado"}), 404
        if not _veiculo_visivel(veiculo, user):
            return jsonify({"erro": "Acesso negado a esta obra"}), 403

        dados = request.get_json(silent=True) or {}
        destino, erro = _resolver_destino(dados, user)
        if erro:
            return erro

        operacao = (dados.get('operacao') or 'movimentacao').strip().lower()
        if operacao not in {'movimentacao', 'cessao_obra', 'retorno_obra'}:
            return jsonify({'erro': 'operacao invalida'}), 400
        if operacao == 'cessao_obra' and destino['local_tipo'] != 'obra':
            return jsonify({'erro': 'A cessao deve ter uma obra como destino'}), 400
        if operacao == 'cessao_obra' and veiculo.local_tipo == 'obra':
            return jsonify({'erro': 'Veiculo ja esta cedido a uma obra; use movimentacao para transferi-lo'}), 400
        if operacao == 'retorno_obra':
            if veiculo.local_tipo != 'obra':
                return jsonify({'erro': 'Somente veiculo cedido a uma obra pode retornar'}), 400
            if destino['local_tipo'] is not None:
                return jsonify({'erro': 'O retorno da obra deve ser para o patio central'}), 400

        observacao = (dados.get('observacao') or '').strip() or None
        rotulo_operacao = {
            'cessao_obra': 'Cessao para obra',
            'retorno_obra': 'Retorno da obra ao patio central',
        }.get(operacao)
        if rotulo_operacao:
            observacao = f'{rotulo_operacao}{": " + observacao if observacao else ""}'[:300]

        mov = FrotaMovimentacao(
            veiculo_id=veiculo.id,
            destino_tipo=(dados.get('destino_tipo') or '').strip(),
            obra_id=destino['obra_id'],
            imovel_id=destino['imovel_id'],
            destino_nome=destino['nome'],
            data_movimentacao=_parse_date(dados.get('data_movimentacao')) or date.today(),
            observacao=observacao,
        )
        _aplicar_destino(veiculo, destino)
        db.session.add(mov)
        db.session.commit()
        return jsonify({"movimentacao": mov.to_dict(), "veiculo": veiculo.to_dict()}), 201
    except Exception as e:
        db.session.rollback()
        logger.exception("Erro em POST /frota/veiculos/<id>/movimentacoes")
        return jsonify({"erro": "Erro ao movimentar veículo"}), 500


# ---------------------------------------------------------------- condutores

def _usuario_notificacao_valido(usuario_id, solicitante):
    """Só gestores podem ligar um login a um motorista (controle de privacidade)."""
    if not usuario_id:
        return None, None
    if not solicitante or solicitante.role not in ('master', 'administrador'):
        return None, (jsonify({'erro': 'Somente gestores podem vincular o login do condutor.'}), 403)
    usuario = db.session.get(User, usuario_id)
    if not usuario:
        return None, (jsonify({'erro': 'Usuário do sistema não encontrado.'}), 400)
    return usuario, None


def _definir_veiculo_do_condutor(condutor, veiculo_id, solicitante, transferir=False):
    """Mantém uma atribuição atual por condutor, numa única transação."""
    veiculo_id_bruto = veiculo_id
    veiculo_id = _to_int(veiculo_id_bruto)
    if veiculo_id is None and veiculo_id_bruto not in (None, ''):
        return None, (jsonify({'erro': 'veiculo_id inválido.'}), 400)
    destino = None
    if veiculo_id:
        if condutor.status != 'ativo':
            return None, (jsonify({'erro': 'Ative o condutor antes de atribuir um veículo.'}), 400)
        destino = (FrotaVeiculo.query
                   .filter(FrotaVeiculo.id == veiculo_id)
                   .with_for_update()
                   .first())
        if not destino:
            return None, (jsonify({'erro': 'Veículo não encontrado.'}), 400)
        if destino.status == 'inativo':
            return None, (jsonify({'erro': 'Não é possível atribuir veículo inativo.'}), 400)
        if not _veiculo_visivel(destino, solicitante):
            return None, (jsonify({'erro': 'Acesso negado a este veículo.'}), 403)
        if destino.condutor_atual_id and destino.condutor_atual_id != condutor.id:
            if not transferir:
                nome = destino.condutor_atual.nome if destino.condutor_atual else 'outro condutor'
                return None, (jsonify({
                    'erro': f'Este veículo já está atribuído a {nome}. Confirme a transferência para continuar.'
                }), 409)
    atuais = (FrotaVeiculo.query
               .filter(FrotaVeiculo.condutor_atual_id == condutor.id,
                       FrotaVeiculo.status != 'inativo')
               .with_for_update()
               .all())
    for veiculo in atuais:
        if not destino or veiculo.id != destino.id:
            veiculo.condutor_atual_id = None
    if destino:
        destino.condutor_atual_id = condutor.id
    return destino, None


@frota_bp.route('/usuarios-notificaveis', methods=['GET'])
@jwt_required()
def listar_usuarios_notificaveis():
    """Lista mínima para um gestor vincular a conta que receberá a multa."""
    user = get_current_user()
    if not user or user.role not in ('master', 'administrador'):
        return jsonify({'erro': 'Acesso negado.'}), 403
    usuarios = User.query.order_by(User.username).all()
    return jsonify([
        {'id': usuario.id, 'username': usuario.username, 'role': usuario.role}
        for usuario in usuarios
    ]), 200

@frota_bp.route('/condutores', methods=['GET'])
@jwt_required()
def listar_condutores():
    try:
        user = get_current_user()
        query = FrotaCondutor.query
        status = request.args.get('status')
        if status:
            query = query.filter(FrotaCondutor.status == status)
        condutores = query.order_by(FrotaCondutor.nome).all()

        # Veículo atual de cada condutor (para a tela de condutores).
        veiculos = {
            condutor_id: (veiculo_id, placa)
            for condutor_id, veiculo_id, placa in db.session.query(
                FrotaVeiculo.condutor_atual_id, FrotaVeiculo.id, FrotaVeiculo.placa
            ).filter(
                FrotaVeiculo.condutor_atual_id.isnot(None),
                FrotaVeiculo.status != 'inativo',
            ).all()
        }
        out = []
        for c in condutores:
            if not _condutor_visivel(c, user):
                continue
            d = c.to_dict()
            veiculo_atual = veiculos.get(c.id)
            d['veiculo_atual_id'] = veiculo_atual[0] if veiculo_atual else None
            d['veiculo_atual_placa'] = veiculo_atual[1] if veiculo_atual else None
            out.append(d)
        return jsonify(out), 200
    except Exception as e:
        logger.exception("Erro em GET /frota/condutores")
        return jsonify({"erro": "Erro ao listar condutores"}), 500


@frota_bp.route('/condutores', methods=['POST'])
@jwt_required()
def criar_condutor():
    try:
        dados = request.get_json(silent=True) or {}
        nome = (dados.get('nome') or '').strip()
        if not nome:
            return jsonify({"erro": "nome é obrigatório"}), 400
        funcionario_id = _to_int(dados.get('funcionario_id'))
        if funcionario_id and not db.session.get(Funcionario, funcionario_id):
            return jsonify({"erro": "Funcionário não encontrado"}), 400
        usuario_id = _to_int(dados.get('usuario_id'))
        _, erro = _usuario_notificacao_valido(usuario_id, get_current_user())
        if erro:
            return erro

        condutor = FrotaCondutor(
            nome=nome,
            cpf=(dados.get('cpf') or '').strip() or None,
            telefone=(dados.get('telefone') or '').strip() or None,
            cnh_numero=(dados.get('cnh_numero') or '').strip() or None,
            cnh_categoria=(dados.get('cnh_categoria') or '').strip().upper() or None,
            cnh_validade=_parse_date(dados.get('cnh_validade')),
            funcionario_id=funcionario_id,
            usuario_id=usuario_id,
            observacao=(dados.get('observacao') or '').strip() or None,
        )
        db.session.add(condutor)
        db.session.flush()
        if 'veiculo_id' in dados:
            _, erro = _definir_veiculo_do_condutor(
                condutor,
                dados.get('veiculo_id'),
                get_current_user(),
                _to_bool(dados.get('transferir_veiculo')),
            )
            if erro:
                db.session.rollback()
                return erro
        db.session.commit()
        return jsonify(condutor.to_dict()), 201
    except IntegrityError:
        db.session.rollback()
        return jsonify({'erro': 'O condutor acabou de ser atribuído a outro veículo. Atualize a tela e tente novamente.'}), 409
    except Exception as e:
        db.session.rollback()
        logger.exception("Erro em POST /frota/condutores")
        return jsonify({"erro": "Erro ao criar condutor"}), 500


@frota_bp.route('/condutores/<int:condutor_id>', methods=['PUT'])
@jwt_required()
def editar_condutor(condutor_id):
    try:
        condutor = db.session.get(FrotaCondutor, condutor_id)
        if not condutor:
            return jsonify({"erro": "Condutor não encontrado"}), 404
        if not _condutor_visivel(condutor, get_current_user()):
            return jsonify({"erro": "Acesso negado"}), 403

        dados = request.get_json(silent=True) or {}
        if 'nome' in dados:
            nome = (dados.get('nome') or '').strip()
            if not nome:
                return jsonify({"erro": "nome não pode ficar vazio"}), 400
            condutor.nome = nome
        if 'funcionario_id' in dados:
            funcionario_id = _to_int(dados.get('funcionario_id'))
            if funcionario_id and not db.session.get(Funcionario, funcionario_id):
                return jsonify({"erro": "Funcionário não encontrado"}), 400
            condutor.funcionario_id = funcionario_id
        if 'usuario_id' in dados:
            usuario_id = _to_int(dados.get('usuario_id'))
            if usuario_id != condutor.usuario_id:
                _, erro = _usuario_notificacao_valido(usuario_id, get_current_user())
                if erro:
                    return erro
                condutor.usuario_id = usuario_id
        if 'status' in dados:
            status = (dados.get('status') or '').strip()
            if status not in ('ativo', 'inativo'):
                return jsonify({"erro": "status inválido (use ativo|inativo)"}), 400
            condutor.status = status
        for campo in ('cpf', 'telefone', 'cnh_numero', 'observacao'):
            if campo in dados:
                setattr(condutor, campo, (dados.get(campo) or '').strip() or None)
        if 'cnh_categoria' in dados:
            condutor.cnh_categoria = (dados.get('cnh_categoria') or '').strip().upper() or None
        if 'cnh_validade' in dados:
            condutor.cnh_validade = _parse_date(dados.get('cnh_validade'))
        if condutor.status == 'inativo':
            # Inativar não pode deixar um motorista indisponível como o
            # condutor atual de um veículo. As multas e abastecimentos já
            # registrados continuam apontando para ele como histórico.
            for veiculo in (FrotaVeiculo.query
                             .filter(FrotaVeiculo.condutor_atual_id == condutor.id,
                                     FrotaVeiculo.status != 'inativo')
                             .with_for_update()
                             .all()):
                veiculo.condutor_atual_id = None
        elif 'veiculo_id' in dados:
            _, erro = _definir_veiculo_do_condutor(
                condutor,
                dados.get('veiculo_id'),
                get_current_user(),
                _to_bool(dados.get('transferir_veiculo')),
            )
            if erro:
                db.session.rollback()
                return erro

        db.session.commit()
        return jsonify(condutor.to_dict()), 200
    except IntegrityError:
        db.session.rollback()
        return jsonify({'erro': 'O condutor acabou de ser atribuído a outro veículo. Atualize a tela e tente novamente.'}), 409
    except Exception as e:
        db.session.rollback()
        logger.exception("Erro em PUT /frota/condutores/<id>")
        return jsonify({"erro": "Erro ao editar condutor"}), 500


@frota_bp.route('/condutores/<int:condutor_id>/veiculo', methods=['PATCH'])
@jwt_required()
def definir_veiculo_do_condutor(condutor_id):
    """Atalho explícito para a atribuição atômica do formulário de condutor."""
    try:
        condutor = db.session.get(FrotaCondutor, condutor_id)
        if not condutor:
            return jsonify({'erro': 'Condutor não encontrado.'}), 404
        solicitante = get_current_user()
        if not _condutor_visivel(condutor, solicitante):
            return jsonify({'erro': 'Acesso negado.'}), 403
        dados = request.get_json(silent=True) or {}
        _, erro = _definir_veiculo_do_condutor(
            condutor, dados.get('veiculo_id'), solicitante, _to_bool(dados.get('transferir_veiculo')),
        )
        if erro:
            db.session.rollback()
            return erro
        db.session.commit()
        return jsonify(condutor.to_dict()), 200
    except IntegrityError:
        db.session.rollback()
        return jsonify({'erro': 'O condutor acabou de ser atribuído a outro veículo. Atualize a tela e tente novamente.'}), 409
    except Exception:
        db.session.rollback()
        logger.exception('Erro em PATCH /frota/condutores/<id>/veiculo')
        return jsonify({'erro': 'Erro ao atribuir veículo ao condutor.'}), 500


@frota_bp.route('/condutores/<int:condutor_id>', methods=['DELETE'])
@jwt_required()
def remover_condutor(condutor_id):
    """Soft delete. Bloqueia se for condutor atual de veículo não-inativo."""
    try:
        condutor = db.session.get(FrotaCondutor, condutor_id)
        if not condutor:
            return jsonify({"erro": "Condutor não encontrado"}), 404
        if not _condutor_visivel(condutor, get_current_user()):
            return jsonify({"erro": "Acesso negado"}), 403
        em_uso = (FrotaVeiculo.query
                  .filter(FrotaVeiculo.condutor_atual_id == condutor_id,
                          FrotaVeiculo.status != 'inativo')
                  .first())
        if em_uso:
            return jsonify({"erro": f"Condutor é o atual do veículo {em_uso.placa} — "
                                    "remova a atribuição antes de inativar"}), 400
        condutor.status = 'inativo'
        db.session.commit()
        return jsonify({"ok": True}), 200
    except Exception as e:
        db.session.rollback()
        logger.exception("Erro em DELETE /frota/condutores/<id>")
        return jsonify({"erro": "Erro ao remover condutor"}), 500


# ---------------------------------------------------------------- documentos

def _anexar_documento(arquivo):
    if not arquivo:
        return None, None
    extensao = os.path.splitext(arquivo.filename)[1].lower()
    mime = _DOC_FORMATOS.get(extensao)
    if mime is None:
        return None, (jsonify(erro='Escolha um PDF ou uma imagem JPG, PNG, WebP ou HEIC/HEIF.'), 400)
    arquivo.seek(0, os.SEEK_END)
    tamanho = arquivo.tell()
    arquivo.seek(0)
    if not 0 < tamanho <= _DOC_LIMITE_BYTES:
        return None, (jsonify(erro='O arquivo deve ter entre 1 byte e 10 MB.'), 400)

    inicio = arquivo.read(16)
    arquivo.seek(0)
    assinaturas = {
        'application/pdf': inicio.startswith(b'%PDF-'),
        'image/jpeg': inicio.startswith(b'\xff\xd8\xff'),
        'image/png': inicio.startswith(b'\x89PNG\r\n\x1a\n'),
        'image/webp': inicio.startswith(b'RIFF') and inicio[8:12] == b'WEBP',
        'image/heic': inicio[4:8] == b'ftyp',
        'image/heif': inicio[4:8] == b'ftyp',
    }
    if not assinaturas[mime]:
        return None, (jsonify(erro='O conteúdo do arquivo não corresponde ao formato indicado.'), 400)
    arquivo.headers['Content-Type'] = mime
    try:
        return storage_service.upload_arquivo(arquivo, 'documentos', bucket=BUCKET_FROTA), None
    except Exception:
        logger.exception('Frota: erro ao enviar documento do veículo')
        return None, (jsonify(erro='Não foi possível anexar o arquivo. Tente novamente.'), 503)


@frota_bp.route('/veiculos/<int:veiculo_id>/documentos', methods=['GET'])
@jwt_required()
def listar_documentos(veiculo_id):
    try:
        veiculo = db.session.get(FrotaVeiculo, veiculo_id)
        if not veiculo:
            return jsonify({"erro": "Veículo não encontrado"}), 404
        if not _veiculo_visivel(veiculo, get_current_user()):
            return jsonify({"erro": "Acesso negado a esta obra"}), 403
        docs = (FrotaDocumento.query
                .filter_by(veiculo_id=veiculo_id)
                .order_by(FrotaDocumento.data_vencimento.asc().nullslast())
                .all())
        return jsonify([d.to_dict() for d in docs]), 200
    except Exception as e:
        logger.exception("Erro em GET /frota/veiculos/<id>/documentos")
        return jsonify({"erro": "Erro ao listar documentos"}), 500


@frota_bp.route('/veiculos/<int:veiculo_id>/documentos', methods=['POST'])
@jwt_required()
def criar_documento(veiculo_id):
    try:
        veiculo = db.session.get(FrotaVeiculo, veiculo_id)
        if not veiculo:
            return jsonify({"erro": "Veículo não encontrado"}), 404
        if not _veiculo_visivel(veiculo, get_current_user()):
            return jsonify({"erro": "Acesso negado a esta obra"}), 403

        dados, arquivo = _dados_e_arquivo()
        tipo = (dados.get('tipo') or '').strip()
        if tipo not in _DOC_TIPOS:
            return jsonify({"erro": f"tipo inválido (use {sorted(_DOC_TIPOS)})"}), 400

        arquivo_url, erro = _anexar_documento(arquivo)
        if erro:
            return erro
        doc = FrotaDocumento(
            veiculo_id=veiculo.id,
            tipo=tipo,
            descricao=(dados.get('descricao') or '').strip() or None,
            data_vencimento=_parse_date(dados.get('data_vencimento')),
            valor=_to_num(dados.get('valor')),
            arquivo_url=arquivo_url,
            observacao=(dados.get('observacao') or '').strip() or None,
        )
        db.session.add(doc)
        db.session.commit()
        return jsonify(doc.to_dict()), 201
    except Exception as e:
        db.session.rollback()
        logger.exception("Erro em POST /frota/veiculos/<id>/documentos")
        return jsonify({"erro": "Erro ao criar documento"}), 500


@frota_bp.route('/documentos/<int:doc_id>', methods=['PUT'])
@jwt_required()
def editar_documento(doc_id):
    try:
        doc = db.session.get(FrotaDocumento, doc_id)
        if not doc:
            return jsonify({"erro": "Documento não encontrado"}), 404
        if not _veiculo_visivel(doc.veiculo, get_current_user()):
            return jsonify({"erro": "Acesso negado a esta obra"}), 403

        dados, arquivo = _dados_e_arquivo()
        if 'tipo' in dados:
            tipo = (dados.get('tipo') or '').strip()
            if tipo not in _DOC_TIPOS:
                return jsonify({"erro": f"tipo inválido (use {sorted(_DOC_TIPOS)})"}), 400
        arquivo_url, erro = _anexar_documento(arquivo)
        if erro:
            return erro
        if 'tipo' in dados:
            doc.tipo = tipo
        if 'descricao' in dados:
            doc.descricao = (dados.get('descricao') or '').strip() or None
        if 'data_vencimento' in dados:
            doc.data_vencimento = _parse_date(dados.get('data_vencimento'))
        if 'valor' in dados:
            doc.valor = _to_num(dados.get('valor'))
        if 'observacao' in dados:
            doc.observacao = (dados.get('observacao') or '').strip() or None
        if arquivo_url:
            doc.arquivo_url = arquivo_url
        db.session.commit()
        return jsonify(doc.to_dict()), 200
    except Exception as e:
        db.session.rollback()
        logger.exception("Erro em PUT /frota/documentos/<id>")
        return jsonify({"erro": "Erro ao editar documento"}), 500


@frota_bp.route('/documentos/<int:doc_id>', methods=['DELETE'])
@jwt_required()
def remover_documento(doc_id):
    try:
        doc = db.session.get(FrotaDocumento, doc_id)
        if not doc:
            return jsonify({"erro": "Documento não encontrado"}), 404
        if not _veiculo_visivel(doc.veiculo, get_current_user()):
            return jsonify({"erro": "Acesso negado a esta obra"}), 403
        db.session.delete(doc)
        db.session.commit()
        return jsonify({"ok": True}), 200
    except Exception as e:
        db.session.rollback()
        logger.exception("Erro em DELETE /frota/documentos/<id>")
        return jsonify({"erro": "Erro ao remover documento"}), 500


# ---------------------------------------------------------------- manutenções

def _filtros_custo(query, modelo):
    """Filtros comuns de manutenções/abastecimentos (?veiculo_id=&obra_id=&local_tipo=&de=&ate=)."""
    veiculo_id = request.args.get('veiculo_id')
    if veiculo_id:
        query = query.filter(modelo.veiculo_id == _to_int(veiculo_id))
    obra_id = request.args.get('obra_id')
    if obra_id:
        query = query.filter(modelo.obra_id == _to_int(obra_id))
    local_tipo = request.args.get('local_tipo')
    if local_tipo == 'sem_local':
        query = query.filter(modelo.local_tipo.is_(None))
    elif local_tipo:
        query = query.filter(modelo.local_tipo == local_tipo)
    campo_data = modelo.data if hasattr(modelo, 'data') else None
    if campo_data is not None:
        de = _parse_date(request.args.get('de'))
        if de:
            query = query.filter(campo_data >= de)
        ate = _parse_date(request.args.get('ate'))
        if ate:
            query = query.filter(campo_data <= ate)
    return query


@frota_bp.route('/manutencoes', methods=['GET'])
@jwt_required()
def listar_manutencoes():
    try:
        user = get_current_user()
        query = _filtro_visibilidade(FrotaManutencao.query, FrotaManutencao.obra_id, user)
        query = _filtros_custo(query, FrotaManutencao)
        itens = query.order_by(FrotaManutencao.data.desc(), FrotaManutencao.id.desc()).all()
        return jsonify([m.to_dict() for m in itens]), 200
    except Exception as e:
        logger.exception("Erro em GET /frota/manutencoes")
        return jsonify({"erro": "Erro ao listar manutenções"}), 500


@frota_bp.route('/manutencoes', methods=['POST'])
@jwt_required()
def criar_manutencao():
    try:
        dados, arquivo = _dados_e_arquivo()
        veiculo_id = _to_int(dados.get('veiculo_id'))
        if not veiculo_id:
            return jsonify({"erro": "veiculo_id é obrigatório"}), 400
        veiculo = db.session.get(FrotaVeiculo, veiculo_id)
        if not veiculo:
            return jsonify({"erro": "Veículo não encontrado"}), 404
        if not _veiculo_visivel(veiculo, get_current_user()):
            return jsonify({"erro": "Acesso negado a esta obra"}), 403

        tipo = (dados.get('tipo') or '').strip()
        if tipo not in _MANUT_TIPOS:
            return jsonify({"erro": f"tipo inválido (use {sorted(_MANUT_TIPOS)})"}), 400
        data = _parse_date(dados.get('data'))
        custo = _to_num(dados.get('custo'))
        if not data or custo is None:
            return jsonify({"erro": "data e custo são obrigatórios"}), 400

        arquivo_url, anexo_falhou = _upload_best_effort(arquivo, 'manutencoes')
        km = _to_int(dados.get('km'))
        manut = FrotaManutencao(
            veiculo_id=veiculo.id,
            tipo=tipo,
            descricao=(dados.get('descricao') or '').strip() or None,
            data=data,
            km=km,
            custo=custo,
            oficina=(dados.get('oficina') or '').strip() or None,
            arquivo_url=arquivo_url,
            observacao=(dados.get('observacao') or '').strip() or None,
            **_snapshot_local(veiculo),
        )
        if km and (veiculo.km_atual is None or km > veiculo.km_atual):
            veiculo.km_atual = km
        db.session.add(manut)
        db.session.commit()
        out = manut.to_dict()
        if anexo_falhou:
            out['aviso'] = 'Manutenção salva, mas o upload do arquivo falhou.'
        return jsonify(out), 201
    except Exception as e:
        db.session.rollback()
        logger.exception("Erro em POST /frota/manutencoes")
        return jsonify({"erro": "Erro ao criar manutenção"}), 500


@frota_bp.route('/manutencoes/<int:item_id>', methods=['PUT'])
@jwt_required()
def editar_manutencao(item_id):
    try:
        manut = db.session.get(FrotaManutencao, item_id)
        if not manut:
            return jsonify({"erro": "Manutenção não encontrada"}), 404
        if not _veiculo_visivel(manut.veiculo, get_current_user()):
            return jsonify({"erro": "Acesso negado a esta obra"}), 403

        dados, arquivo = _dados_e_arquivo()
        if 'tipo' in dados:
            tipo = (dados.get('tipo') or '').strip()
            if tipo not in _MANUT_TIPOS:
                return jsonify({"erro": f"tipo inválido (use {sorted(_MANUT_TIPOS)})"}), 400
            manut.tipo = tipo
        if 'data' in dados:
            data = _parse_date(dados.get('data'))
            if not data:
                return jsonify({"erro": "data inválida (YYYY-MM-DD)"}), 400
            manut.data = data
        if 'custo' in dados:
            custo = _to_num(dados.get('custo'))
            if custo is None:
                return jsonify({"erro": "custo inválido"}), 400
            manut.custo = custo
        if 'km' in dados:
            manut.km = _to_int(dados.get('km'))
        for campo in ('descricao', 'oficina', 'observacao'):
            if campo in dados:
                setattr(manut, campo, (dados.get(campo) or '').strip() or None)
        aviso = None
        if arquivo:
            arquivo_url, anexo_falhou = _upload_best_effort(arquivo, 'manutencoes')
            if arquivo_url:
                manut.arquivo_url = arquivo_url
            if anexo_falhou:
                aviso = 'Manutenção salva, mas o upload do arquivo falhou.'

        db.session.commit()
        out = manut.to_dict()
        if aviso:
            out['aviso'] = aviso
        return jsonify(out), 200
    except Exception as e:
        db.session.rollback()
        logger.exception("Erro em PUT /frota/manutencoes/<id>")
        return jsonify({"erro": "Erro ao editar manutenção"}), 500


@frota_bp.route('/manutencoes/<int:item_id>', methods=['DELETE'])
@jwt_required()
def remover_manutencao(item_id):
    try:
        manut = db.session.get(FrotaManutencao, item_id)
        if not manut:
            return jsonify({"erro": "Manutenção não encontrada"}), 404
        if not _veiculo_visivel(manut.veiculo, get_current_user()):
            return jsonify({"erro": "Acesso negado a esta obra"}), 403
        db.session.delete(manut)
        db.session.commit()
        return jsonify({"ok": True}), 200
    except Exception as e:
        db.session.rollback()
        logger.exception("Erro em DELETE /frota/manutencoes/<id>")
        return jsonify({"erro": "Erro ao remover manutenção"}), 500


# ------------------------------------------------------ postos de combustível

@frota_bp.route('/postos-combustivel', methods=['GET'])
@jwt_required()
def listar_postos_combustivel():
    try:
        postos = (FrotaPostoCombustivel.query
                  .filter(FrotaPostoCombustivel.ativo.is_(True))
                  .order_by(FrotaPostoCombustivel.nome.asc()).all())
        return jsonify([posto.to_dict() for posto in postos]), 200
    except Exception:
        logger.exception("Erro em GET /frota/postos-combustivel")
        return jsonify({"erro": "Erro ao listar postos de combustível"}), 500


@frota_bp.route('/postos-combustivel', methods=['POST'])
@jwt_required()
def criar_posto_combustivel():
    try:
        dados = request.get_json(silent=True) or {}
        nome = posto_combustivel_service.limpar_nome(dados.get('nome'))
        if not nome:
            return jsonify({"erro": "nome é obrigatório"}), 400
        existente = FrotaPostoCombustivel.query.filter_by(
            nome_normalizado=posto_combustivel_service.normalizar_nome(nome),
        ).first()
        posto = posto_combustivel_service.resolver_posto({
            'novo_posto_nome': nome,
            'unidade': dados.get('unidade'),
        })
        db.session.commit()
        return jsonify(posto.to_dict()), 200 if existente else 201
    except posto_combustivel_service.PostoInvalido as exc:
        db.session.rollback()
        return jsonify({"erro": str(exc)}), 400
    except IntegrityError:
        db.session.rollback()
        return jsonify({"erro": "Já existe um posto com este nome"}), 409
    except Exception:
        db.session.rollback()
        logger.exception("Erro em POST /frota/postos-combustivel")
        return jsonify({"erro": "Erro ao cadastrar posto de combustível"}), 500


# ------------------------------------------- recargas / saldo dos postos

def _nomes_usuarios(ids):
    """criado_por_id é referência fraca: resolve os nomes em uma query só."""
    alvos = {i for i in ids if i}
    if not alvos:
        return {}
    return {
        u.id: u.username
        for u in User.query.filter(User.id.in_(alvos)).all()
    }


@frota_bp.route('/postos-combustivel/saldos', methods=['GET'])
@jwt_required()
def listar_saldos_postos():
    """Saldo pré-pago por posto (recargas - abastecimentos).

    Só gestor vê: o número é consolidado da empresa e não passa pelo filtro
    de obra que o resto do módulo aplica. Sem esta guarda, um usuário comum
    com o módulo Frota liberado veria o gasto de obras que ele não pode ver.
    """
    try:
        user = get_current_user()
        if not _eh_gestor(user):
            return jsonify({
                "erro": "Somente master ou administrador podem ver o saldo dos postos",
            }), 403
        incluir_inativos = _to_bool(request.args.get('incluir_inativos'))
        return jsonify(posto_combustivel_service.saldos(
            incluir_inativos=incluir_inativos,
        )), 200
    except Exception:
        logger.exception("Erro em GET /frota/postos-combustivel/saldos")
        return jsonify({"erro": "Erro ao calcular saldo dos postos"}), 500


@frota_bp.route('/postos-combustivel/<int:posto_id>', methods=['PATCH'])
@jwt_required()
def editar_posto_combustivel(posto_id):
    """Renomeia o posto, troca a unidade do saldo ou inativa. Só gestor."""
    try:
        user = get_current_user()
        if not _eh_gestor(user):
            return jsonify({
                "erro": "Somente master ou administrador podem editar postos",
            }), 403
        posto = db.session.get(FrotaPostoCombustivel, posto_id)
        if not posto:
            return jsonify({"erro": "Posto de combustível não encontrado"}), 404

        dados = request.get_json(silent=True) or {}
        if 'nome' in dados:
            nome = posto_combustivel_service.limpar_nome(dados.get('nome'))
            if not nome:
                return jsonify({"erro": "nome é obrigatório"}), 400
            normalizado = posto_combustivel_service.normalizar_nome(nome)
            conflito = FrotaPostoCombustivel.query.filter(
                FrotaPostoCombustivel.nome_normalizado == normalizado,
                FrotaPostoCombustivel.id != posto.id,
            ).first()
            if conflito:
                return jsonify({"erro": "Já existe um posto com este nome"}), 400
            posto.nome = nome
            posto.nome_normalizado = normalizado
        if 'unidade' in dados:
            # Trocar a unidade reinterpreta os movimentos já lançados: o saldo
            # passa a somar a outra coluna. Por isso só é permitido enquanto o
            # posto não tem movimento — depois disso o caminho é cadastrar
            # outro posto, para não reescrever história.
            nova = posto_combustivel_service.limpar_unidade(dados.get('unidade'))
            atual = posto_combustivel_service.unidade_de(posto)
            if nova != atual:
                tem_movimento = (FrotaPostoRecarga.query
                                 .filter_by(posto_id=posto.id).first() is not None)
                if tem_movimento:
                    return jsonify({
                        "erro": "Este posto já tem recargas lançadas; a unidade não "
                                "pode mudar. Cadastre outro posto com a unidade certa.",
                    }), 400
                posto.unidade = nova
        if 'ativo' in dados:
            posto.ativo = _to_bool(dados.get('ativo'))

        db.session.commit()
        return jsonify(posto.to_dict()), 200
    except posto_combustivel_service.PostoInvalido as exc:
        db.session.rollback()
        return jsonify({"erro": str(exc)}), 400
    except IntegrityError:
        db.session.rollback()
        return jsonify({"erro": "Já existe um posto com este nome"}), 400
    except Exception:
        db.session.rollback()
        logger.exception("Erro em PATCH /frota/postos-combustivel/<id>")
        return jsonify({"erro": "Erro ao editar posto de combustível"}), 500


@frota_bp.route('/postos-combustivel/<int:posto_id>/saldo', methods=['PUT'])
@jwt_required()
def ajustar_saldo_posto(posto_id):
    """O operador digita o saldo que o posto diz que ele tem.

    O que fica gravado é a DIFERENÇA em relação ao saldo calculado, como um
    movimento de ajuste. Assim o saldo continua derivado (movimentos menos
    abastecimentos) e segue caindo sozinho a cada abastecimento — e o
    histórico de quem lançou o quê não é apagado.
    """
    try:
        user = get_current_user()
        if not _eh_gestor(user):
            return jsonify({
                "erro": "Somente master ou administrador podem ajustar o saldo",
            }), 403
        posto = db.session.get(FrotaPostoCombustivel, posto_id)
        if not posto or not posto.ativo:
            return jsonify({"erro": "Posto de combustível não encontrado"}), 404

        dados = request.get_json(silent=True) or {}
        if 'saldo' not in dados:
            return jsonify({"erro": "saldo é obrigatório"}), 400
        ajuste, saldo = posto_combustivel_service.ajustar_saldo(
            posto, dados.get('saldo'),
            criado_por_id=user.id if user else None,
            observacao=dados.get('observacao'),
        )
        db.session.commit()
        return jsonify({
            "ok": True,
            "saldo": saldo,
            "unidade": posto_combustivel_service.unidade_de(posto),
            "ajuste": ajuste.to_dict(
                criado_por_nome=user.username if user else None,
            ) if ajuste else None,
        }), 200
    except posto_combustivel_service.PostoInvalido as exc:
        db.session.rollback()
        return jsonify({"erro": str(exc)}), 400
    except Exception:
        db.session.rollback()
        logger.exception("Erro em PUT /frota/postos-combustivel/<id>/saldo")
        return jsonify({"erro": "Erro ao ajustar o saldo do posto"}), 500


@frota_bp.route('/postos-combustivel/recargas', methods=['GET'])
@jwt_required()
def listar_recargas_postos():
    """?posto_id= &de= &ate= — últimas recargas lançadas. Só gestor."""
    try:
        user = get_current_user()
        if not _eh_gestor(user):
            return jsonify({
                "erro": "Somente master ou administrador podem ver as recargas dos postos",
            }), 403
        query = FrotaPostoRecarga.query
        posto_id = _to_int(request.args.get('posto_id'))
        if posto_id:
            query = query.filter(FrotaPostoRecarga.posto_id == posto_id)
        de = _parse_date(request.args.get('de'))
        if de:
            query = query.filter(FrotaPostoRecarga.data >= de)
        ate = _parse_date(request.args.get('ate'))
        if ate:
            query = query.filter(FrotaPostoRecarga.data <= ate)
        itens = (query.order_by(FrotaPostoRecarga.data.desc(),
                                FrotaPostoRecarga.id.desc())
                 .limit(300).all())
        nomes = _nomes_usuarios(r.criado_por_id for r in itens)
        return jsonify([
            r.to_dict(criado_por_nome=nomes.get(r.criado_por_id)) for r in itens
        ]), 200
    except Exception:
        logger.exception("Erro em GET /frota/postos-combustivel/recargas")
        return jsonify({"erro": "Erro ao listar recargas"}), 500


@frota_bp.route('/postos-combustivel/<int:posto_id>/recargas', methods=['POST'])
@jwt_required()
def criar_recarga_posto(posto_id):
    """Crédito colocado na conta do posto. Só gestor lança (é dinheiro)."""
    try:
        user = get_current_user()
        if not _eh_gestor(user):
            return jsonify({
                "erro": "Somente master ou administrador podem lançar recargas",
            }), 403
        posto = db.session.get(FrotaPostoCombustivel, posto_id)
        if not posto or not posto.ativo:
            return jsonify({"erro": "Posto de combustível não encontrado"}), 404

        dados = request.get_json(silent=True) or {}
        recarga = posto_combustivel_service.criar_recarga(posto, {
            'data': _parse_date(dados.get('data')) or date.today(),
            'valor': dados.get('valor'),
            'litros': dados.get('litros'),
            'observacao': dados.get('observacao'),
        }, criado_por_id=user.id if user else None)
        db.session.commit()
        return jsonify(recarga.to_dict(
            criado_por_nome=user.username if user else None,
        )), 201
    except posto_combustivel_service.PostoInvalido as exc:
        db.session.rollback()
        return jsonify({"erro": str(exc)}), 400
    except Exception:
        db.session.rollback()
        logger.exception("Erro em POST /frota/postos-combustivel/<id>/recargas")
        return jsonify({"erro": "Erro ao lançar recarga"}), 500


@frota_bp.route('/postos-combustivel/recargas/<int:recarga_id>', methods=['DELETE'])
@jwt_required()
def remover_recarga_posto(recarga_id):
    try:
        user = get_current_user()
        if not user or user.role != 'master':
            return jsonify({"erro": "Somente o master pode excluir recargas"}), 403
        recarga = db.session.get(FrotaPostoRecarga, recarga_id)
        if not recarga:
            return jsonify({"erro": "Recarga não encontrada"}), 404
        db.session.delete(recarga)
        db.session.commit()
        return jsonify({"ok": True}), 200
    except Exception:
        db.session.rollback()
        logger.exception("Erro em DELETE /frota/postos-combustivel/recargas/<id>")
        return jsonify({"erro": "Erro ao remover recarga"}), 500


@frota_bp.route('/postos-combustivel/<int:posto_id>/extrato', methods=['GET'])
@jwt_required()
def extrato_posto(posto_id):
    """Recargas e abastecimentos do posto na mesma linha do tempo.

    Só gestor: o extrato traz placa e modelo de veículo de qualquer obra.
    A guarda vem antes da busca do posto para não vazar nem a existência dele.
    """
    try:
        user = get_current_user()
        if not _eh_gestor(user):
            return jsonify({
                "erro": "Somente master ou administrador podem ver o extrato do posto",
            }), 403
        posto = db.session.get(FrotaPostoCombustivel, posto_id)
        if not posto:
            return jsonify({"erro": "Posto de combustível não encontrado"}), 404
        return jsonify(posto_combustivel_service.extrato(
            posto,
            de=_parse_date(request.args.get('de')),
            ate=_parse_date(request.args.get('ate')),
        )), 200
    except Exception:
        logger.exception("Erro em GET /frota/postos-combustivel/<id>/extrato")
        return jsonify({"erro": "Erro ao montar o extrato do posto"}), 500


# ---------------------------------------------------------------- abastecimentos

@frota_bp.route('/abastecimentos', methods=['GET'])
@jwt_required()
def listar_abastecimentos():
    try:
        user = get_current_user()
        query = _filtro_visibilidade(FrotaAbastecimento.query, FrotaAbastecimento.obra_id, user)
        query = _filtros_custo(query, FrotaAbastecimento)
        itens = query.order_by(FrotaAbastecimento.data.desc(), FrotaAbastecimento.id.desc()).all()
        return jsonify([a.to_dict() for a in itens]), 200
    except Exception as e:
        logger.exception("Erro em GET /frota/abastecimentos")
        return jsonify({"erro": "Erro ao listar abastecimentos"}), 500


@frota_bp.route('/abastecimentos', methods=['POST'])
@jwt_required()
def criar_abastecimento():
    try:
        dados, _ = _dados_e_arquivo()
        veiculo_id = _to_int(dados.get('veiculo_id'))
        if not veiculo_id:
            return jsonify({"erro": "veiculo_id é obrigatório"}), 400
        veiculo = db.session.get(FrotaVeiculo, veiculo_id)
        if not veiculo:
            return jsonify({"erro": "Veículo não encontrado"}), 404
        if not _veiculo_visivel(veiculo, get_current_user()):
            return jsonify({"erro": "Acesso negado a esta obra"}), 403

        data = _parse_date(dados.get('data'))
        valor = _to_num(dados.get('valor'))
        if not data or valor is None:
            return jsonify({"erro": "data e valor são obrigatórios"}), 400
        condutor_id = _to_int(dados.get('condutor_id'))
        if condutor_id and not db.session.get(FrotaCondutor, condutor_id):
            return jsonify({"erro": "Condutor não encontrado"}), 400

        litros = _to_num(dados.get('litros'))
        km = _to_int(dados.get('km'))
        try:
            posto_cadastro = posto_combustivel_service.resolver_posto(dados)
        except posto_combustivel_service.PostoInvalido as exc:
            return jsonify({"erro": str(exc)}), 400
        abast = FrotaAbastecimento(
            veiculo_id=veiculo.id,
            data=data,
            litros=litros,
            valor=valor,
            km=km,
            preco_litro=abastecimento_service.calcular_preco_litro(valor, litros),
            combustivel=(dados.get('combustivel') or '').strip() or None,
            posto=posto_cadastro.nome if posto_cadastro else None,
            posto_id=posto_cadastro.id if posto_cadastro else None,
            condutor_id=condutor_id,
            observacao=(dados.get('observacao') or '').strip() or None,
            **_snapshot_local(veiculo),
        )
        if km and (veiculo.km_atual is None or km > veiculo.km_atual):
            veiculo.km_atual = km
        db.session.add(abast)
        db.session.commit()
        return jsonify(abast.to_dict()), 201
    except Exception as e:
        db.session.rollback()
        logger.exception("Erro em POST /frota/abastecimentos")
        return jsonify({"erro": "Erro ao criar abastecimento"}), 500


@frota_bp.route('/abastecimentos/<int:item_id>', methods=['PUT'])
@jwt_required()
def editar_abastecimento(item_id):
    try:
        user = get_current_user()
        if not user or user.role != 'master':
            return jsonify({"erro": "Somente o master pode editar abastecimentos"}), 403

        abast = db.session.get(FrotaAbastecimento, item_id)
        if not abast:
            return jsonify({"erro": "Abastecimento não encontrado"}), 404
        if not _veiculo_visivel(abast.veiculo, get_current_user()):
            return jsonify({"erro": "Acesso negado a esta obra"}), 403

        dados = request.get_json(silent=True) or {}
        if 'data' in dados:
            data = _parse_date(dados.get('data'))
            if not data:
                return jsonify({"erro": "data inválida (YYYY-MM-DD)"}), 400
            if data > date.today():
                return jsonify({"erro": "A data do abastecimento não pode ser futura"}), 400
            abast.data = data
        if 'valor' in dados:
            valor = _to_num(dados.get('valor'))
            if valor is None:
                return jsonify({"erro": "valor inválido"}), 400
            if valor <= 0:
                return jsonify({"erro": "valor deve ser maior que zero"}), 400
            abast.valor = valor
        if 'litros' in dados:
            litros = _to_num(dados.get('litros'))
            if litros is not None and litros <= 0:
                return jsonify({"erro": "litros deve ser maior que zero"}), 400
            abast.litros = litros
        if 'km' in dados:
            km = _to_int(dados.get('km'))
            if km is not None and km <= 0:
                return jsonify({"erro": "km deve ser maior que zero"}), 400
            abast.km = km
        if 'condutor_id' in dados:
            condutor_id = _to_int(dados.get('condutor_id'))
            if condutor_id and not db.session.get(FrotaCondutor, condutor_id):
                return jsonify({"erro": "Condutor não encontrado"}), 400
            abast.condutor_id = condutor_id
        for campo in ('combustivel', 'observacao'):
            if campo in dados:
                setattr(abast, campo, (dados.get(campo) or '').strip() or None)
        if any(campo in dados for campo in ('posto_id', 'novo_posto_nome', 'posto')):
            try:
                posto_cadastro = posto_combustivel_service.resolver_posto(dados)
            except posto_combustivel_service.PostoInvalido as exc:
                return jsonify({"erro": str(exc)}), 400
            abast.posto = posto_cadastro.nome if posto_cadastro else None
            abast.posto_id = posto_cadastro.id if posto_cadastro else None

        abast.preco_litro = abastecimento_service.calcular_preco_litro(
            abast.valor, abast.litros,
        )

        solicitacoes = FrotaAbastecimentoSolicitacao.query.filter(or_(
            FrotaAbastecimentoSolicitacao.abastecimento_id == abast.id,
            FrotaAbastecimentoSolicitacao.id == abast.solicitacao_id,
        )).all()
        for solicitacao in solicitacoes:
            solicitacao.data_abastecimento = abast.data
            solicitacao.valor_total = abast.valor
            solicitacao.litros = abast.litros
            solicitacao.preco_litro = abast.preco_litro
            solicitacao.km = abast.km
            solicitacao.posto = abast.posto
            solicitacao.posto_id = abast.posto_id
            solicitacao.combustivel = abast.combustivel
            solicitacao.condutor_id = abast.condutor_id

        if abast.km and (abast.veiculo.km_atual is None or abast.km > abast.veiculo.km_atual):
            abast.veiculo.km_atual = abast.km

        db.session.commit()
        return jsonify(abast.to_dict()), 200
    except Exception as e:
        db.session.rollback()
        logger.exception("Erro em PUT /frota/abastecimentos/<id>")
        return jsonify({"erro": "Erro ao editar abastecimento"}), 500


@frota_bp.route('/abastecimentos/<int:item_id>', methods=['DELETE'])
@jwt_required()
def remover_abastecimento(item_id):
    try:
        user = get_current_user()
        if not user or user.role != 'master':
            return jsonify({"erro": "Somente o master pode excluir abastecimentos"}), 403
        abast = db.session.get(FrotaAbastecimento, item_id)
        if not abast:
            return jsonify({"erro": "Abastecimento não encontrado"}), 404

        # A referência entre autorização e abastecimento é fraca para manter
        # compatibilidade com as tabelas existentes. Ao remover o abastecimento,
        # apaga também a autorização concluída correspondente; assim ela não
        # continua aparecendo como "Registrado" sem existir na lista.
        solicitacoes = FrotaAbastecimentoSolicitacao.query.filter(or_(
            FrotaAbastecimentoSolicitacao.abastecimento_id == abast.id,
            FrotaAbastecimentoSolicitacao.id == abast.solicitacao_id,
        )).all()
        solicitacao_ids = [s.id for s in solicitacoes]
        for solicitacao in solicitacoes:
            db.session.delete(solicitacao)
        db.session.delete(abast)
        db.session.commit()
        return jsonify({"ok": True, "solicitacoes_removidas": solicitacao_ids}), 200
    except Exception as e:
        db.session.rollback()
        logger.exception("Erro em DELETE /frota/abastecimentos/<id>")
        return jsonify({"erro": "Erro ao remover abastecimento"}), 500


# ------------------------------------------ solicitações de abastecimento

_SOLICITACAO_VALIDADE_HORAS = 48


def _solicitacao_visivel(sol, user):
    return _veiculo_visivel(sol.veiculo, user) if sol.veiculo else True


@frota_bp.route('/abastecimento-solicitacoes', methods=['GET'])
@jwt_required()
def listar_solicitacoes_abastecimento():
    """?status=pendente|concluida|cancelada|expirada &veiculo_id=

    'expirada' não existe no banco (é derivado de expira_em), então esse
    filtro é aplicado em memória sobre as pendentes."""
    try:
        user = get_current_user()
        query = FrotaAbastecimentoSolicitacao.query.join(
            FrotaVeiculo, FrotaAbastecimentoSolicitacao.veiculo_id == FrotaVeiculo.id,
        )
        query = _filtro_visibilidade(query, FrotaVeiculo.obra_id, user)
        veiculo_id = _to_int(request.args.get('veiculo_id'))
        if veiculo_id:
            query = query.filter(FrotaAbastecimentoSolicitacao.veiculo_id == veiculo_id)

        status = (request.args.get('status') or '').strip()
        if status in ('pendente', 'expirada'):
            query = query.filter(FrotaAbastecimentoSolicitacao.status == 'pendente')
        elif status:
            query = query.filter(FrotaAbastecimentoSolicitacao.status == status)

        itens = query.order_by(FrotaAbastecimentoSolicitacao.criado_em.desc()).all()
        saida = [s.to_dict() for s in itens]
        if status in ('pendente', 'expirada'):
            saida = [s for s in saida if s['status'] == status]
        return jsonify(saida), 200
    except Exception:
        logger.exception("Erro em GET /frota/abastecimento-solicitacoes")
        return jsonify({"erro": "Erro ao listar solicitações de abastecimento"}), 500


@frota_bp.route('/abastecimento-solicitacoes', methods=['POST'])
@jwt_required()
def criar_solicitacao_abastecimento():
    """Gera o link que o motorista abre pra registrar o abastecimento."""
    try:
        dados = request.get_json(silent=True) or {}
        veiculo_id = _to_int(dados.get('veiculo_id'))
        if not veiculo_id:
            return jsonify({"erro": "veiculo_id é obrigatório"}), 400
        veiculo = db.session.get(FrotaVeiculo, veiculo_id)
        if not veiculo:
            return jsonify({"erro": "Veículo não encontrado"}), 404
        user = get_current_user()
        if not _veiculo_visivel(veiculo, user):
            return jsonify({"erro": "Acesso negado a esta obra"}), 403
        if veiculo.status in ('vendido', 'inativo'):
            return jsonify({"erro": f"Veículo {veiculo.status} — não é possível autorizar abastecimento"}), 400

        if not dados.get('posto_id'):
            return jsonify({"erro": "Selecione o posto cadastrado para autorizar o abastecimento."}), 400
        try:
            posto = posto_combustivel_service.resolver_posto({'posto_id': dados['posto_id']}, permitir_criar=False)
        except posto_combustivel_service.PostoInvalido as exc:
            return jsonify({"erro": str(exc)}), 400

        condutor_id = _to_int(dados.get('condutor_id')) or veiculo.condutor_atual_id
        if condutor_id and not db.session.get(FrotaCondutor, condutor_id):
            return jsonify({"erro": "Condutor não encontrado"}), 400

        limite_valor = _to_num(dados.get('limite_valor'))
        if limite_valor is not None and limite_valor <= 0:
            return jsonify({"erro": "limite_valor deve ser maior que zero"}), 400

        horas = _to_int(dados.get('validade_horas')) or _SOLICITACAO_VALIDADE_HORAS
        if horas < 1 or horas > 720:
            return jsonify({"erro": "validade_horas deve estar entre 1 e 720"}), 400

        # Colisão de token é praticamente impossível com 24 bytes, mas o retry
        # evita um 500 se acontecer.
        token = None
        for _ in range(5):
            candidato = secrets.token_urlsafe(24)
            if not FrotaAbastecimentoSolicitacao.query.filter_by(token=candidato).first():
                token = candidato
                break
        if not token:
            return jsonify({"erro": "Não foi possível gerar o link. Tente novamente."}), 500

        sol = FrotaAbastecimentoSolicitacao(
            veiculo_id=veiculo.id,
            condutor_id=condutor_id,
            token=token,
            status='pendente',
            posto_id=posto.id,
            posto=posto.nome,
            combustivel=(dados.get('combustivel') or veiculo.combustivel or None),
            limite_valor=limite_valor,
            observacao=(dados.get('observacao') or '').strip()[:300] or None,
            criado_por_id=user.id if user else None,
            expira_em=datetime.utcnow() + timedelta(hours=horas),
        )
        db.session.add(sol)
        db.session.commit()
        out = sol.to_dict()
        out['url'] = f'https://obraly.uk/abastecimento/{token}'
        return jsonify(out), 201
    except Exception:
        db.session.rollback()
        logger.exception("Erro em POST /frota/abastecimento-solicitacoes")
        return jsonify({"erro": "Erro ao criar solicitação de abastecimento"}), 500


@frota_bp.route('/abastecimento-solicitacoes/<int:sol_id>/cancelar', methods=['PATCH'])
@jwt_required()
def cancelar_solicitacao_abastecimento(sol_id):
    """Invalida o link — o motorista que já o tiver recebido não consegue mais
    enviar. Solicitação concluída não volta atrás (o abastecimento já existe;
    para desfazê-lo, remova o abastecimento)."""
    try:
        sol = db.session.get(FrotaAbastecimentoSolicitacao, sol_id)
        if not sol:
            return jsonify({"erro": "Solicitação não encontrada"}), 404
        if not _solicitacao_visivel(sol, get_current_user()):
            return jsonify({"erro": "Acesso negado a esta obra"}), 403
        if sol.status == 'concluida':
            return jsonify({"erro": "Solicitação já concluída — remova o abastecimento"}), 400
        sol.status = 'cancelada'
        db.session.commit()
        return jsonify(sol.to_dict()), 200
    except Exception:
        db.session.rollback()
        logger.exception("Erro em PATCH /frota/abastecimento-solicitacoes/<id>/cancelar")
        return jsonify({"erro": "Erro ao cancelar solicitação"}), 500


@frota_bp.route('/abastecimento-solicitacoes/<int:sol_id>', methods=['DELETE'])
@jwt_required()
def remover_solicitacao_abastecimento(sol_id):
    """Remove autorização sem abastecimento, exclusivamente pelo master.

    Autorizações concluídas com abastecimento íntegro precisam ser removidas
    pelo endpoint do abastecimento, que apaga os dois registros juntos e evita
    deixar dados órfãos.
    """
    try:
        user = get_current_user()
        if not user or user.role != 'master':
            return jsonify({"erro": "Somente o master pode excluir autorizações"}), 403

        sol = db.session.get(FrotaAbastecimentoSolicitacao, sol_id)
        if not sol:
            return jsonify({"erro": "Solicitação não encontrada"}), 404

        abastecimento = None
        if sol.abastecimento_id:
            abastecimento = db.session.get(FrotaAbastecimento, sol.abastecimento_id)
        if not abastecimento:
            abastecimento = FrotaAbastecimento.query.filter_by(solicitacao_id=sol.id).first()
        if abastecimento:
            return jsonify({
                "erro": "Esta autorização possui abastecimento. Exclua o abastecimento; "
                        "a autorização será removida junto."
            }), 400

        db.session.delete(sol)
        db.session.commit()
        return jsonify({"ok": True}), 200
    except Exception:
        db.session.rollback()
        logger.exception("Erro em DELETE /frota/abastecimento-solicitacoes/<id>")
        return jsonify({"erro": "Erro ao remover autorização"}), 500


@frota_bp.route('/veiculos/<int:veiculo_id>/consumo', methods=['GET'])
@jwt_required()
def consumo_veiculo(veiculo_id):
    """Histórico de abastecimentos do veículo com km/l, R$/km e médias."""
    try:
        veiculo = db.session.get(FrotaVeiculo, veiculo_id)
        if not veiculo:
            return jsonify({"erro": "Veículo não encontrado"}), 404
        if not _veiculo_visivel(veiculo, get_current_user()):
            return jsonify({"erro": "Acesso negado a esta obra"}), 403
        out = abastecimento_service.historico_consumo(
            veiculo_id,
            de=_parse_date(request.args.get('de')),
            ate=_parse_date(request.args.get('ate')),
        )
        out['veiculo'] = veiculo.to_dict()
        return jsonify(out), 200
    except Exception:
        logger.exception("Erro em GET /frota/veiculos/<id>/consumo")
        return jsonify({"erro": "Erro ao calcular consumo do veículo"}), 500


# ---------------------------------------------------------------- multas

@frota_bp.route('/efrotas/status', methods=['GET'])
@jwt_required()
def status_efrotas():
    """Estado seguro da integração para o painel de Multas."""
    try:
        user = get_current_user()
        if not _eh_gestor(user):
            return jsonify({'erro': 'Somente gestores podem consultar a integração e-Frotas.'}), 403
        ultima = (FrotaEFrotasSincronizacao.query
                  .order_by(FrotaEFrotasSincronizacao.iniciado_em.desc())
                  .first())
        excecoes = (FrotaEFrotasEvento.query
                     .filter(FrotaEFrotasEvento.status.in_(('pendente', 'erro')))
                     .count())
        consulta = status_consulta_efrotas()
        return jsonify({
            'webhook_configurado': bool((os.environ.get('EFROTAS_WEBHOOK_TOKEN') or '').strip()),
            'consulta': consulta,
            'ultima_sincronizacao': ultima.to_dict() if ultima else None,
            'excecoes_pendentes': excecoes,
        }), 200
    except Exception:
        logger.exception('Erro em GET /frota/efrotas/status')
        return jsonify({'erro': 'Erro ao consultar o status do e-Frotas.'}), 500


@frota_bp.route('/efrotas/excecoes', methods=['GET'])
@jwt_required()
def listar_excecoes_efrotas():
    """Eventos que precisam de veículo/dado corrigido antes de reprocessar."""
    try:
        user = get_current_user()
        if not _eh_gestor(user):
            return jsonify({'erro': 'Somente gestores podem ver exceções do e-Frotas.'}), 403
        eventos = (FrotaEFrotasEvento.query
                   .filter(FrotaEFrotasEvento.status.in_(('pendente', 'erro')))
                   .order_by(FrotaEFrotasEvento.recebido_em.desc())
                   .limit(100)
                   .all())
        return jsonify([evento.to_dict() for evento in eventos]), 200
    except Exception:
        logger.exception('Erro em GET /frota/efrotas/excecoes')
        return jsonify({'erro': 'Erro ao listar exceções do e-Frotas.'}), 500


@frota_bp.route('/efrotas/excecoes/<int:evento_id>/reprocessar', methods=['POST'])
@jwt_required()
def reprocessar_excecao_efrotas(evento_id):
    try:
        user = get_current_user()
        if not _eh_gestor(user):
            return jsonify({'erro': 'Somente gestores podem reprocessar exceções do e-Frotas.'}), 403
        evento = db.session.get(FrotaEFrotasEvento, evento_id)
        if not evento:
            return jsonify({'erro': 'Evento não encontrado.'}), 404
        resultado = processar_evento_efrotas(
            evento.payload, notificar=True, atribuir_condutor=False,
        )
        return jsonify({'ok': True, **resultado}), 200
    except Exception:
        logger.exception('Erro em POST /frota/efrotas/excecoes/<id>/reprocessar')
        return jsonify({'erro': 'Erro ao reprocessar o evento e-Frotas.'}), 500


@frota_bp.route('/efrotas/sincronizacoes', methods=['GET'])
@jwt_required()
def listar_sincronizacoes_efrotas():
    try:
        user = get_current_user()
        if not _eh_gestor(user):
            return jsonify({'erro': 'Somente gestores podem ver sincronizações do e-Frotas.'}), 403
        itens = (FrotaEFrotasSincronizacao.query
                 .order_by(FrotaEFrotasSincronizacao.iniciado_em.desc())
                 .limit(20)
                 .all())
        return jsonify([item.to_dict() for item in itens]), 200
    except Exception:
        logger.exception('Erro em GET /frota/efrotas/sincronizacoes')
        return jsonify({'erro': 'Erro ao listar sincronizações do e-Frotas.'}), 500


@frota_bp.route('/efrotas/sincronizacoes', methods=['POST'])
@jwt_required()
def sincronizar_infracoes_efrotas():
    """Importa infrações pendentes por placa em janelas anuais, sem alertas.

    A consulta oficial não retorna multas que já foram pagas/canceladas. A
    execução é serial e auditada para respeitar o limite do fornecedor e poder
    ser repetida sem criar duplicidades.
    """
    user = get_current_user()
    if not _eh_gestor(user):
        return jsonify({'erro': 'Somente gestores podem sincronizar o e-Frotas.'}), 403

    dados = request.get_json(silent=True) or {}
    data_inicio = _parse_date(dados.get('data_inicio'))
    data_fim = _parse_date(dados.get('data_fim')) or date.today()
    if not data_inicio:
        return jsonify({'erro': 'Informe data_inicio no formato YYYY-MM-DD.'}), 400
    if data_fim < data_inicio:
        return jsonify({'erro': 'data_fim não pode ser anterior a data_inicio.'}), 400
    if data_fim > date.today():
        return jsonify({'erro': 'data_fim não pode estar no futuro.'}), 400
    if (data_fim - data_inicio).days > _EFROTAS_MAX_DIAS_POR_SINCRONIZACAO:
        return jsonify({
            'erro': 'Escolha um período de no máximo um ano por sincronização. '
                    'Para um histórico maior, faça uma consulta por ano.'
        }), 400

    ids_brutos = dados.get('veiculo_ids')
    if ids_brutos is not None and not isinstance(ids_brutos, list):
        return jsonify({'erro': 'veiculo_ids deve ser uma lista.'}), 400
    ids = {_to_int(valor) for valor in (ids_brutos or [])}
    ids.discard(None)
    veiculos = _filtro_visibilidade(
        FrotaVeiculo.query, FrotaVeiculo.obra_id, user
    ).filter(FrotaVeiculo.status != 'inativo')
    if ids:
        veiculos = veiculos.filter(FrotaVeiculo.id.in_(ids))
    veiculos = veiculos.order_by(FrotaVeiculo.placa).all()
    if ids and len(veiculos) != len(ids):
        return jsonify({'erro': 'Um ou mais veículos não existem ou não estão acessíveis.'}), 400
    if not veiculos:
        return jsonify({'erro': 'Nenhum veículo elegível para sincronizar.'}), 400
    if len(veiculos) > _EFROTAS_MAX_VEICULOS_POR_SINCRONIZACAO:
        return jsonify({
            'erro': f'Selecione no máximo {_EFROTAS_MAX_VEICULOS_POR_SINCRONIZACAO} veículos por sincronização. '
                    'Faça lotes sucessivos para evitar timeout.'
        }), 400

    sync = FrotaEFrotasSincronizacao(
        solicitado_por_id=user.id,
        data_inicio=data_inicio,
        data_fim=data_fim,
        placas=[veiculo.placa for veiculo in veiculos],
    )
    db.session.add(sync)
    db.session.commit()

    try:
        estado_consulta = status_consulta_efrotas()
        if not estado_consulta['habilitada']:
            raise EFrotasConfiguracaoErro(estado_consulta['mensagem'])
        for indice, veiculo in enumerate(veiculos):
            for janela_inicio, janela_fim in _janelas_anuais(data_inicio, data_fim):
                try:
                    infracoes = consultar_infracoes_por_placa(
                        veiculo.placa, janela_inicio, janela_fim,
                    )
                    sync.eventos_recebidos += len(infracoes)
                    for infracao in infracoes:
                        resultado = processar_evento_efrotas(
                            infracao,
                            notificar=False,
                            atribuir_condutor=False,
                            placa_consultada=veiculo.placa,
                        )
                        situacao = resultado.get('situacao')
                        if situacao == 'importada':
                            sync.importadas += 1
                        elif situacao == 'atualizada':
                            sync.atualizadas += 1
                        elif situacao == 'duplicada':
                            sync.duplicadas += 1
                        elif situacao == 'pendente':
                            sync.ignoradas += 1
                        else:
                            sync.erros += 1
                    db.session.commit()
                except EFrotasConsultaErro as exc:
                    sync.erros += 1
                    sync.mensagem = str(exc)[:500]
                    db.session.commit()
                # 5 chamadas/s é conservador frente ao limite documentado do
                # fornecedor e evita que uma frota grande seja bloqueada.
                if indice < len(veiculos) - 1 or janela_fim < data_fim:
                    time.sleep(0.2)

        sync.status = 'parcial' if sync.erros else 'concluida'
        sync.finalizado_em = datetime.utcnow()
        if not sync.mensagem:
            sync.mensagem = (
                'Consulta concluída. O e-Frotas retorna apenas infrações pendentes; '
                'quitadas ou canceladas devem permanecer no histórico manual/CSV.'
            )
        db.session.commit()
        return jsonify(sync.to_dict()), 200
    except EFrotasConfiguracaoErro as exc:
        sync.status = 'erro'
        sync.mensagem = str(exc)[:500]
        sync.finalizado_em = datetime.utcnow()
        db.session.commit()
        return jsonify({'erro': str(exc), 'sincronizacao': sync.to_dict()}), 503
    except Exception:
        db.session.rollback()
        logger.exception('Erro em POST /frota/efrotas/sincronizacoes')
        # A tentativa já existe, por isso a UI não fica sem diagnóstico.
        try:
            sync = db.session.get(FrotaEFrotasSincronizacao, sync.id)
            if sync:
                sync.status = 'erro'
                sync.mensagem = 'Erro interno durante a sincronização.'
                sync.finalizado_em = datetime.utcnow()
                db.session.commit()
        except Exception:
            db.session.rollback()
        return jsonify({'erro': 'Erro ao sincronizar infrações do e-Frotas.'}), 500

@frota_bp.route('/multas', methods=['GET'])
@jwt_required()
def listar_multas():
    try:
        user = get_current_user()
        # Multas não têm snapshot de obra — visibilidade herda do veículo.
        query = FrotaMulta.query.join(FrotaVeiculo, FrotaMulta.veiculo_id == FrotaVeiculo.id)
        query = _filtro_visibilidade(query, FrotaVeiculo.obra_id, user)
        veiculo_id = request.args.get('veiculo_id')
        if veiculo_id:
            query = query.filter(FrotaMulta.veiculo_id == _to_int(veiculo_id))
        status = request.args.get('status')
        if status:
            query = query.filter(FrotaMulta.status_pagamento == status)
        origem = (request.args.get('origem') or '').strip().lower()
        if origem in {'manual', 'efrotas'}:
            query = query.filter(FrotaMulta.origem == origem)
        situacao_efrotas = (request.args.get('situacao_efrotas') or '').strip().lower()
        if situacao_efrotas in {'ativa', 'suspensa', 'cancelada'}:
            query = query.filter(FrotaMulta.situacao_efrotas == situacao_efrotas)
        de = _parse_date(request.args.get('de'))
        if de:
            query = query.filter(FrotaMulta.data_infracao >= de)
        ate = _parse_date(request.args.get('ate'))
        if ate:
            query = query.filter(FrotaMulta.data_infracao <= ate)
        busca = (request.args.get('q') or '').strip()
        if busca:
            termo = f'%{busca}%'
            query = query.filter(or_(
                FrotaVeiculo.placa.ilike(termo),
                FrotaMulta.numero_auto_infracao.ilike(termo),
                FrotaMulta.codigo_orgao_autuador.ilike(termo),
                FrotaMulta.descricao.ilike(termo),
            ))
        condutor_id = request.args.get('condutor_id')
        if condutor_id:
            query = query.filter(FrotaMulta.condutor_id == _to_int(condutor_id))
        itens = query.order_by(FrotaMulta.data_infracao.desc(), FrotaMulta.id.desc()).all()
        return jsonify([m.to_dict() for m in itens]), 200
    except Exception as e:
        logger.exception("Erro em GET /frota/multas")
        return jsonify({"erro": "Erro ao listar multas"}), 500


@frota_bp.route('/multas', methods=['POST'])
@jwt_required()
def criar_multa():
    try:
        dados, arquivo = _dados_e_arquivo()
        veiculo_id = _to_int(dados.get('veiculo_id'))
        if not veiculo_id:
            return jsonify({"erro": "veiculo_id é obrigatório"}), 400
        veiculo = db.session.get(FrotaVeiculo, veiculo_id)
        if not veiculo:
            return jsonify({"erro": "Veículo não encontrado"}), 404
        if not _veiculo_visivel(veiculo, get_current_user()):
            return jsonify({"erro": "Acesso negado a esta obra"}), 403

        data_infracao = _parse_date(dados.get('data_infracao'))
        valor = _to_num(dados.get('valor'))
        if not data_infracao or valor is None:
            return jsonify({"erro": "data_infracao e valor são obrigatórios"}), 400
        status = (dados.get('status_pagamento') or 'pendente').strip()
        if status not in _MULTA_STATUS:
            return jsonify({"erro": f"status_pagamento inválido (use {sorted(_MULTA_STATUS)})"}), 400
        condutor_id = _to_int(dados.get('condutor_id'))
        if condutor_id and not db.session.get(FrotaCondutor, condutor_id):
            return jsonify({"erro": "Condutor não encontrado"}), 400

        arquivo_url, anexo_falhou = _upload_best_effort(arquivo, 'multas')
        multa = FrotaMulta(
            veiculo_id=veiculo.id,
            data_infracao=data_infracao,
            descricao=(dados.get('descricao') or '').strip() or None,
            valor=valor,
            pontos=_to_int(dados.get('pontos')),
            condutor_id=condutor_id,
            status_pagamento=status,
            data_pagamento=_parse_date(dados.get('data_pagamento')),
            arquivo_url=arquivo_url,
            observacao=(dados.get('observacao') or '').strip() or None,
        )
        db.session.add(multa)
        db.session.commit()
        out = multa.to_dict()
        if anexo_falhou:
            out['aviso'] = 'Multa salva, mas o upload do arquivo falhou.'
        return jsonify(out), 201
    except Exception as e:
        db.session.rollback()
        logger.exception("Erro em POST /frota/multas")
        return jsonify({"erro": "Erro ao criar multa"}), 500


@frota_bp.route('/multas/<int:item_id>', methods=['PUT'])
@jwt_required()
def editar_multa(item_id):
    try:
        multa = db.session.get(FrotaMulta, item_id)
        if not multa:
            return jsonify({"erro": "Multa não encontrada"}), 404
        if not _veiculo_visivel(multa.veiculo, get_current_user()):
            return jsonify({"erro": "Acesso negado a esta obra"}), 403

        dados, arquivo = _dados_e_arquivo()
        # A fonte oficial continua sendo o e-Frotas. A equipe pode registrar
        # gestão interna (responsável, pagamento, contestação, observação e
        # anexo), mas não deve sobrescrever AIT, valor, data ou descrição que
        # serão atualizados por um evento oficial posterior.
        if multa.origem == 'efrotas':
            campos_oficiais = {'data_infracao', 'valor', 'pontos', 'descricao'}
            if any(campo in dados for campo in campos_oficiais):
                return jsonify({
                    'erro': 'Dados oficiais de uma infração e-Frotas não podem ser alterados manualmente.'
                }), 400
        if 'data_infracao' in dados:
            data_infracao = _parse_date(dados.get('data_infracao'))
            if not data_infracao:
                return jsonify({"erro": "data_infracao inválida (YYYY-MM-DD)"}), 400
            multa.data_infracao = data_infracao
        if 'valor' in dados:
            valor = _to_num(dados.get('valor'))
            if valor is None:
                return jsonify({"erro": "valor inválido"}), 400
            multa.valor = valor
        if 'status_pagamento' in dados:
            status = (dados.get('status_pagamento') or '').strip()
            if status not in _MULTA_STATUS:
                return jsonify({"erro": f"status_pagamento inválido (use {sorted(_MULTA_STATUS)})"}), 400
            multa.status_pagamento = status
        if 'data_pagamento' in dados:
            multa.data_pagamento = _parse_date(dados.get('data_pagamento'))
        if 'pontos' in dados:
            multa.pontos = _to_int(dados.get('pontos'))
        if 'condutor_id' in dados:
            condutor_id = _to_int(dados.get('condutor_id'))
            if condutor_id and not db.session.get(FrotaCondutor, condutor_id):
                return jsonify({"erro": "Condutor não encontrado"}), 400
            multa.condutor_id = condutor_id
        for campo in ('descricao', 'observacao'):
            if campo in dados:
                setattr(multa, campo, (dados.get(campo) or '').strip() or None)
        aviso = None
        if arquivo:
            arquivo_url, anexo_falhou = _upload_best_effort(arquivo, 'multas')
            if arquivo_url:
                multa.arquivo_url = arquivo_url
            if anexo_falhou:
                aviso = 'Multa salva, mas o upload do arquivo falhou.'

        db.session.commit()
        out = multa.to_dict()
        if aviso:
            out['aviso'] = aviso
        return jsonify(out), 200
    except Exception as e:
        db.session.rollback()
        logger.exception("Erro em PUT /frota/multas/<id>")
        return jsonify({"erro": "Erro ao editar multa"}), 500


@frota_bp.route('/multas/<int:item_id>', methods=['DELETE'])
@jwt_required()
def remover_multa(item_id):
    try:
        multa = db.session.get(FrotaMulta, item_id)
        if not multa:
            return jsonify({"erro": "Multa não encontrada"}), 404
        if not _veiculo_visivel(multa.veiculo, get_current_user()):
            return jsonify({"erro": "Acesso negado a esta obra"}), 403
        if multa.origem == 'efrotas':
            return jsonify({
                'erro': 'Infrações importadas do e-Frotas são preservadas para auditoria. '
                        'Atualize o pagamento, a contestação ou aguarde uma alteração oficial.'
            }), 400
        db.session.delete(multa)
        db.session.commit()
        return jsonify({"ok": True}), 200
    except Exception as e:
        db.session.rollback()
        logger.exception("Erro em DELETE /frota/multas/<id>")
        return jsonify({"erro": "Erro ao remover multa"}), 500


# ---------------------------------------------------------------- imóveis / arquivo / dashboard

@frota_bp.route('/imoveis-admin', methods=['GET'])
@jwt_required()
def listar_imoveis_admin():
    """Lista de imóveis do patrimônio (banco admin, read-only). SEMPRE 200 —
    integração indisponível degrada para lista vazia + aviso."""
    imoveis, aviso = admin_read_service.listar_imoveis()
    return jsonify({"imoveis": imoveis, "aviso": aviso}), 200


@frota_bp.route('/arquivo/<tipo>/<int:item_id>', methods=['GET'])
@jwt_required()
def obter_arquivo(tipo, item_id):
    """Retorna signed URL do arquivo sob auth.

    O abastecimento guarda o comprovante em `comprovante_url` (os demais usam
    `arquivo_url`) — daí o campo por tipo em vez de um atributo fixo."""
    try:
        modelos = {
            'documento': (FrotaDocumento, 'arquivo_url'),
            'manutencao': (FrotaManutencao, 'arquivo_url'),
            'multa': (FrotaMulta, 'arquivo_url'),
            'abastecimento': (FrotaAbastecimento, 'comprovante_url'),
        }
        entrada = modelos.get(tipo)
        if not entrada:
            return jsonify({"erro": "tipo inválido (use documento|manutencao|multa|abastecimento)"}), 400
        modelo, campo = entrada
        obj = db.session.get(modelo, item_id)
        if obj and not _veiculo_visivel(obj.veiculo, get_current_user()):
            return jsonify({"erro": "Acesso negado a esta obra"}), 403
        path = getattr(obj, campo) if obj else None
        if not path:
            return jsonify({"erro": "Arquivo não encontrado"}), 404
        return jsonify({"url": storage_service.signed_url(path, bucket=BUCKET_FROTA)}), 200
    except RuntimeError as e:
        return jsonify({"erro": "Erro interno no servidor"}), 503
    except Exception as e:
        logger.exception("Erro em GET /frota/arquivo/<tipo>/<id>")
        return jsonify({"erro": "Erro ao obter arquivo"}), 500


@frota_bp.route('/dashboard', methods=['GET'])
@jwt_required()
def obter_dashboard():
    try:
        user = get_current_user()
        competencia = request.args.get('competencia') or date.today().strftime('%Y-%m')
        try:
            inicio, fim = _competencia_range(competencia)
        except Exception:
            return jsonify({"erro": "competencia inválida (use YYYY-MM)"}), 400
        hoje = date.today()
        limite_30d = hoje + timedelta(days=30)

        veiculos = _filtro_visibilidade(
            FrotaVeiculo.query, FrotaVeiculo.obra_id, user
        ).filter(FrotaVeiculo.status != 'inativo').all()
        veiculo_ids = [v.id for v in veiculos]

        def _soma(modelo, campo_data, campo_valor, filtros=()):
            if not veiculo_ids:
                return 0.0
            q = (db.session.query(db.func.coalesce(db.func.sum(campo_valor), 0))
                 .filter(modelo.veiculo_id.in_(veiculo_ids),
                         campo_data >= inicio, campo_data <= fim))
            for f in filtros:
                q = q.filter(f)
            return float(q.scalar() or 0)

        total_manutencoes = _soma(FrotaManutencao, FrotaManutencao.data, FrotaManutencao.custo)
        total_abastecimentos = _soma(FrotaAbastecimento, FrotaAbastecimento.data,
                                     FrotaAbastecimento.valor)
        total_multas = _soma(FrotaMulta, FrotaMulta.data_pagamento, FrotaMulta.valor,
                             (FrotaMulta.status_pagamento == 'paga',))

        # Documentos vencidos / a vencer (30d) dos veículos visíveis não-inativos.
        docs_alerta = []
        if veiculo_ids:
            docs_alerta = (FrotaDocumento.query
                           .filter(FrotaDocumento.veiculo_id.in_(veiculo_ids),
                                   FrotaDocumento.data_vencimento.isnot(None),
                                   FrotaDocumento.data_vencimento <= limite_30d)
                           .order_by(FrotaDocumento.data_vencimento)
                           .all())
        docs_vencidos = [d for d in docs_alerta if d.data_vencimento < hoje]
        docs_a_vencer = [d for d in docs_alerta if d.data_vencimento >= hoje]

        cnhs_alerta = [
            c for c in (FrotaCondutor.query
                        .filter(FrotaCondutor.status == 'ativo',
                                FrotaCondutor.cnh_validade.isnot(None),
                                FrotaCondutor.cnh_validade <= limite_30d)
                        .order_by(FrotaCondutor.cnh_validade)
                        .all())
            if _condutor_visivel(c, user)
        ]

        multas_pendentes = []
        multas_prazos_urgentes = []
        if veiculo_ids:
            multas_pendentes = (FrotaMulta.query
                                .filter(FrotaMulta.veiculo_id.in_(veiculo_ids),
                                        FrotaMulta.status_pagamento == 'pendente',
                                        or_(
                                            FrotaMulta.situacao_efrotas.is_(None),
                                            FrotaMulta.situacao_efrotas != 'cancelada',
                                        ))
                                .order_by(FrotaMulta.data_infracao.desc())
                                .all())
            multas_prazos_urgentes = [
                multa for multa in multas_pendentes
                if (multa.data_limite_defesa or multa.data_vencimento_penalidade)
                and (multa.data_limite_defesa or multa.data_vencimento_penalidade) <= hoje + timedelta(days=7)
            ]

        # Custo por local (snapshot) na competência: manutenções + abastecimentos.
        custo_local = {}
        if veiculo_ids:
            for modelo, campo_valor, campo_data in (
                (FrotaManutencao, FrotaManutencao.custo, FrotaManutencao.data),
                (FrotaAbastecimento, FrotaAbastecimento.valor, FrotaAbastecimento.data),
            ):
                linhas = (db.session.query(
                              modelo.local_tipo, modelo.local_nome,
                              db.func.coalesce(db.func.sum(campo_valor), 0))
                          .filter(modelo.veiculo_id.in_(veiculo_ids),
                                  campo_data >= inicio, campo_data <= fim)
                          .group_by(modelo.local_tipo, modelo.local_nome)
                          .all())
                for local_tipo, local_nome, total in linhas:
                    chave = (local_tipo or 'sem_local', local_nome or 'Sem local')
                    custo_local[chave] = custo_local.get(chave, 0.0) + float(total or 0)
        custo_por_local = sorted(
            [{'local_tipo': lt, 'local_nome': ln, 'total': round(t, 2)}
             for (lt, ln), t in custo_local.items()],
            key=lambda x: -x['total'],
        )

        return jsonify({
            'competencia': competencia,
            'veiculos_ativos': len([v for v in veiculos if v.status == 'ativo']),
            'veiculos_em_manutencao': len([v for v in veiculos if v.status == 'em_manutencao']),
            'custo_mes': {
                'manutencoes': round(total_manutencoes, 2),
                'abastecimentos': round(total_abastecimentos, 2),
                'multas_pagas': round(total_multas, 2),
                'total': round(total_manutencoes + total_abastecimentos + total_multas, 2),
            },
            'documentos_vencidos': [d.to_dict() for d in docs_vencidos],
            'documentos_a_vencer': [d.to_dict() for d in docs_a_vencer],
            'cnhs_a_vencer': [c.to_dict() for c in cnhs_alerta],
            'multas_pendentes': [m.to_dict() for m in multas_pendentes[:8]],
            'multas_prazos_urgentes': [m.to_dict() for m in multas_prazos_urgentes[:8]],
            'custo_por_local': custo_por_local,
        }), 200
    except Exception as e:
        logger.exception("Erro em GET /frota/dashboard")
        return jsonify({"erro": "Erro ao montar dashboard"}), 500
