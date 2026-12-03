from datetime import date
from decimal import Decimal, ROUND_HALF_UP

from flask import Blueprint, jsonify, request
from flask_jwt_extended import jwt_required

from extensions import db
from models.cronograma_financeiro_servico import CronogramaFinanceiroServico
from models.obra import Obra
from models.servico import Servico
from services.auth_service import get_current_user, user_has_access_to_obra, user_tem_modulo
from services.planejamento_service import PlanejamentoValidationError, start_of_week


cronograma_financeiro_bp = Blueprint('cronograma_financeiro', __name__)
CRONOGRAMA_URL = '/obras/<int:obra_id>/cronograma-financeiro/semanal'


def _acesso_obra(obra_id):
    user = get_current_user()
    if not user:
        return jsonify(erro='Usuário não encontrado.'), 401
    if not user_tem_modulo(user, 'obras') or not user_has_access_to_obra(user, obra_id):
        return jsonify(erro='Acesso negado para esta obra.'), 403
    if db.session.get(Obra, obra_id) is None:
        return jsonify(erro='Obra não encontrada.'), 404
    return None


def _total_centavos(servico):
    mao_de_obra = Decimal(str(servico.valor_global_mao_de_obra or 0))
    material = Decimal(str(servico.valor_global_material or 0))
    if not mao_de_obra.is_finite() or not material.is_finite():
        return 0
    total = (mao_de_obra + material) * 100
    return int(max(0, total.to_integral_value(rounding=ROUND_HALF_UP)))


def _serializar(servico, plano):
    return {
        'id': servico.id,
        'nome': servico.nome,
        'total_centavos': _total_centavos(servico),
        'previsao': {
            'semana_inicio': plano.semana_inicio.isoformat(),
            'valor_semanal_centavos': plano.valor_semanal_centavos,
        } if plano else None,
    }


@cronograma_financeiro_bp.get(CRONOGRAMA_URL)
@jwt_required()
def listar_previsao_semanal(obra_id):
    if erro := _acesso_obra(obra_id):
        return erro
    linhas = (
        db.session.query(Servico, CronogramaFinanceiroServico)
        .outerjoin(CronogramaFinanceiroServico, CronogramaFinanceiroServico.servico_id == Servico.id)
        .filter(Servico.obra_id == obra_id)
        .order_by(Servico.nome, Servico.id)
        .all()
    )
    return jsonify(servicos=[_serializar(servico, plano) for servico, plano in linhas])


@cronograma_financeiro_bp.route(f'{CRONOGRAMA_URL}/servicos/<int:servico_id>', methods=['PUT', 'DELETE'])
@jwt_required()
def alterar_previsao_semanal(obra_id, servico_id):
    if erro := _acesso_obra(obra_id):
        return erro
    # Serializa a criação, a edição e a remoção da previsão do mesmo serviço.
    servico = Servico.query.filter_by(obra_id=obra_id, id=servico_id).with_for_update().first()
    if servico is None:
        return jsonify(erro='Serviço não encontrado nesta obra.'), 404

    plano = db.session.get(CronogramaFinanceiroServico, servico_id)
    if request.method == 'DELETE':
        if plano is not None:
            db.session.delete(plano)
            db.session.commit()
        return jsonify(_serializar(servico, None))

    dados = request.get_json(silent=True)
    if not isinstance(dados, dict):
        return jsonify(erro='Informe a semana de início e o valor semanal.'), 400
    inicio = dados.get('semana_inicio')
    if not isinstance(inicio, str) or not inicio:
        return jsonify(erro='Informe a semana de início.'), 400
    try:
        semana_inicio = start_of_week(inicio)
    except PlanejamentoValidationError:
        return jsonify(erro='Informe uma data válida para o início.'), 400

    valor = dados.get('valor_semanal_centavos')
    total = _total_centavos(servico)
    if type(valor) is not int or not 0 < valor <= min(total, 2**53 - 1):
        return jsonify(erro='O valor semanal deve ser positivo e caber no valor total do serviço.'), 400
    semanas = (total + valor - 1) // valor
    if (semanas - 1) * 7 + 6 > (date.max - semana_inicio).days:
        return jsonify(erro='A previsão ultrapassa o limite de datas. Aumente o valor semanal.'), 400

    if plano is None:
        plano = CronogramaFinanceiroServico(servico_id=servico_id)
        db.session.add(plano)
    plano.semana_inicio = semana_inicio
    plano.valor_semanal_centavos = valor
    resposta = _serializar(servico, plano)
    db.session.commit()
    return jsonify(resposta)
