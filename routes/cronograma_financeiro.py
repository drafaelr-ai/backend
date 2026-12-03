from datetime import date
from decimal import Decimal, ROUND_HALF_UP

from flask import Blueprint, jsonify, request, send_file
from flask_jwt_extended import jwt_required
from sqlalchemy.orm import selectinload

from extensions import db
from models.cronograma_financeiro_servico import (
    CronogramaFinanceiroGrupo,
    CronogramaFinanceiroGrupoItem,
    CronogramaFinanceiroServico,
    CronogramaFinanceiroTitulo,
)
from models.obra import Obra
from models.servico import Servico
from services.auth_service import get_current_user, user_has_access_to_obra, user_tem_modulo
from services.cronograma_financeiro_pdf import gerar_cronograma_financeiro_pdf
from services.financeiro_service import calcular_totais_pagos_por_servico
from services.planejamento_service import PlanejamentoValidationError, parse_iso_date
from services.previsao_financeira_service import titulos_em_aberto


cronograma_financeiro_bp = Blueprint('cronograma_financeiro', __name__)
CRONOGRAMA_URL = '/obras/<int:obra_id>/cronograma-financeiro/semanal'
LANCAMENTOS_URL = '/previsao-financeira/lancamentos'


def _obras_disponiveis():
    user = get_current_user()
    if not user:
        return {}, (jsonify(erro='Usuário não encontrado.'), 401)
    if not user_tem_modulo(user, 'obras'):
        return {}, (jsonify(erro='Acesso negado à previsão financeira.'), 403)

    consulta = db.session.query(Obra.id, Obra.nome)
    if user.role not in ('master', 'administrador'):
        consulta = consulta.filter(Obra.id.in_([obra.id for obra in user.obras_permitidas]))
    filtro = request.args.get('obra_id')
    if filtro is not None:
        if not filtro.isascii() or not filtro.isdecimal() or len(filtro) > 10 or not 0 < int(filtro) <= 2**31 - 1:
            return {}, (jsonify(erro='Informe uma obra válida.'), 400)
        obra_id = int(filtro)
        if not user_has_access_to_obra(user, obra_id):
            return {}, (jsonify(erro='Acesso negado para esta obra.'), 403)
        consulta = consulta.filter(Obra.id == obra_id)
    obras = dict(consulta.all())
    if filtro is not None and not obras:
        return {}, (jsonify(erro='Obra não encontrada.'), 404)
    return obras, None


@cronograma_financeiro_bp.get(LANCAMENTOS_URL)
@jwt_required()
def listar_lancamentos_da_previsao():
    obras, erro = _obras_disponiveis()
    if erro:
        return erro
    return _responder_lancamentos(obras)


def _responder_lancamentos(obras):
    resposta = jsonify(lancamentos=titulos_em_aberto(obras))
    resposta.cache_control.no_store = True
    return resposta


@cronograma_financeiro_bp.patch(LANCAMENTOS_URL)
@jwt_required()
def programar_lancamentos_da_previsao():
    obras, erro = _obras_disponiveis()
    if erro:
        return erro
    dados = request.get_json(silent=True)
    alteracoes = dados.get('alteracoes') if isinstance(dados, dict) else None
    if not isinstance(alteracoes, list) or not alteracoes:
        return jsonify(erro='Selecione os lançamentos para atualizar.'), 400

    # O lote atualiza apenas a previsão, em uma transação serializada por obra.
    db.session.query(Obra.id).filter(Obra.id.in_(obras)).order_by(Obra.id).with_for_update().all()
    atuais = {titulo['id']: titulo for titulo in titulos_em_aberto(obras)}
    novos_planos = {}
    try:
        for alteracao in alteracoes:
            if not isinstance(alteracao, dict) or not isinstance(alteracao.get('id'), str):
                raise ValueError('Identificação de lançamento inválida.')
            identificador = alteracao['id']
            titulo = atuais.get(identificador)
            if titulo is None:
                return jsonify(erro='Um lançamento deixou de estar disponível. Atualize a lista e tente novamente.'), 409
            incluido = alteracao.get('incluido')
            if type(incluido) is not bool or identificador in novos_planos:
                raise ValueError('Seleção de lançamentos inválida.')
            data_prevista = None
            if incluido:
                data_prevista = parse_iso_date(
                    alteracao.get('data_prevista'), 'Data prevista', required=not titulo['data_vencimento'],
                )
            novos_planos[identificador] = (incluido, data_prevista)
    except ValueError as erro:
        return jsonify(erro=str(erro)), 400

    for identificador, (incluido, data_prevista) in novos_planos.items():
        titulo = atuais[identificador]
        chave = (titulo['tipo'], titulo['titulo_id'])
        plano = db.session.get(CronogramaFinanceiroTitulo, chave)
        if incluido:
            if plano is None:
                plano = CronogramaFinanceiroTitulo(tipo=chave[0], titulo_id=chave[1])
                db.session.add(plano)
            plano.obra_id = titulo['obra_id']
            plano.data_prevista = data_prevista
        elif plano and plano.obra_id == titulo['obra_id']:
            db.session.delete(plano)

    db.session.commit()
    return _responder_lancamentos(obras)


@cronograma_financeiro_bp.get(f'{LANCAMENTOS_URL}/pdf')
@jwt_required()
def exportar_lancamentos_da_previsao():
    obras, erro = _obras_disponiveis()
    if erro:
        return erro
    try:
        de = parse_iso_date(request.args.get('de'), 'Data inicial', required=True)
        ate = parse_iso_date(request.args.get('ate'), 'Data final', required=True)
        if de > ate:
            return jsonify(erro='A data final deve ser igual ou posterior à data inicial.'), 400
        titulos = [
            {
                'id': titulo['id'],
                'nome': f"{titulo['nome']} · {titulo['obra_nome']}" if len(obras) > 1 else titulo['nome'],
                'total_centavos': titulo['total_centavos'],
                'previsao': {
                    'semana_inicio': titulo['data_prevista'],
                    'valor_semanal_centavos': titulo['total_centavos'],
                },
            }
            for titulo in titulos_em_aberto(obras) if titulo['incluido'] and titulo['data_prevista']
        ]
        escopo = next(iter(obras.values())) if len(obras) == 1 else 'Todas as obras disponíveis'
        pdf = gerar_cronograma_financeiro_pdf(
            f'Lançamentos do Financeiro · {escopo}', titulos, [], de, ate, coluna_item='Lançamento',
        )
    except ValueError as erro:
        return jsonify(erro=str(erro)), 400
    return _responder_pdf(pdf, f'previsao-financeira-{de}-{ate}.pdf')


def _acesso_obra(obra_id, bloquear=False):
    user = get_current_user()
    if not user:
        return jsonify(erro='Usuário não encontrado.'), 401
    if not user_tem_modulo(user, 'obras') or not user_has_access_to_obra(user, obra_id):
        return jsonify(erro='Acesso negado para esta obra.'), 403
    # Serializa alterações de previsão e de composição dos grupos da obra.
    if db.session.get(Obra, obra_id, with_for_update=bloquear) is None:
        return jsonify(erro='Obra não encontrada.'), 404
    return None


def _total_centavos(servico):
    mao_de_obra = Decimal(str(servico.valor_global_mao_de_obra or 0))
    material = Decimal(str(servico.valor_global_material or 0))
    if not mao_de_obra.is_finite() or not material.is_finite():
        return 0
    total = (mao_de_obra + material) * 100
    return int(max(0, total.to_integral_value(rounding=ROUND_HALF_UP)))


def _valores_dos_servicos(obra_id, servicos):
    servicos = list(servicos)
    pagos = calcular_totais_pagos_por_servico(obra_id, [servico.id for servico in servicos])
    valores = {}
    for servico in servicos:
        total = _total_centavos(servico)
        pago = max(0, int((pagos.get(servico.id, Decimal(0)) * 100).to_integral_value(rounding=ROUND_HALF_UP)))
        valores[servico.id] = {
            'total_centavos': total, 'pago_centavos': pago, 'saldo_centavos': max(0, total - pago),
        }
    return valores


def _serializar(servico, plano, valores):
    return {'id': servico.id, 'nome': servico.nome, **valores, 'previsao': _serializar_previsao(plano)}


def _serializar_previsao(plano):
    if not plano or plano.semana_inicio is None:
        return None
    return {
        'semana_inicio': plano.semana_inicio.isoformat(),
        'valor_semanal_centavos': plano.valor_semanal_centavos,
    }


def _serializar_grupo(grupo, totais):
    ids = sorted(item.servico_id for item in grupo.itens if item.servico_id in totais)
    return {
        'id': grupo.id,
        'nome': grupo.nome,
        'servico_ids': ids,
        **{campo: sum(totais[servico_id][campo] for servico_id in ids)
           for campo in ('total_centavos', 'pago_centavos', 'saldo_centavos')},
        'previsao': _serializar_previsao(grupo),
    }


def _validar_previsao(dados, total):
    if not isinstance(dados, dict):
        raise ValueError('Informe a data de início e o valor semanal.')
    inicio = dados.get('semana_inicio')
    if not isinstance(inicio, str) or not inicio:
        raise ValueError('Informe a data de início.')
    try:
        data_inicio = parse_iso_date(inicio, 'Início da previsão', required=True)
    except PlanejamentoValidationError as erro:
        raise ValueError('Informe uma data válida para o início.') from erro

    valor = dados.get('valor_semanal_centavos')
    if type(valor) is not int or not 0 < valor <= min(total, 2**53 - 1):
        raise ValueError('O valor semanal deve ser positivo e caber no saldo a programar.')
    semanas = (total + valor - 1) // valor
    if (semanas - 1) * 7 > (date.max - data_inicio).days:
        raise ValueError('A previsão ultrapassa o limite de datas. Aumente o valor semanal.')
    return data_inicio, valor


def _totais_dos_itens(obra_id, ids):
    servicos = (Servico.query.filter(Servico.obra_id == obra_id, Servico.id.in_(ids))
                .order_by(Servico.id).with_for_update().all())
    return _valores_dos_servicos(obra_id, servicos)


def _previsoes_da_obra(obra_id):
    linhas = (
        db.session.query(Servico, CronogramaFinanceiroServico)
        .outerjoin(CronogramaFinanceiroServico, CronogramaFinanceiroServico.servico_id == Servico.id)
        .filter(Servico.obra_id == obra_id)
        .order_by(Servico.nome, Servico.id)
        .all()
    )
    totais = _valores_dos_servicos(obra_id, (servico for servico, _ in linhas))
    servicos = [_serializar(servico, plano, totais[servico.id]) for servico, plano in linhas]
    grupos = (CronogramaFinanceiroGrupo.query.filter_by(obra_id=obra_id)
              .options(selectinload(CronogramaFinanceiroGrupo.itens))
              .order_by(CronogramaFinanceiroGrupo.nome, CronogramaFinanceiroGrupo.id).all())
    return servicos, [_serializar_grupo(grupo, totais) for grupo in grupos]


@cronograma_financeiro_bp.get(CRONOGRAMA_URL)
@jwt_required()
def listar_previsao_semanal(obra_id):
    if erro := _acesso_obra(obra_id):
        return erro
    servicos, grupos = _previsoes_da_obra(obra_id)
    return jsonify(servicos=servicos, grupos=grupos)


@cronograma_financeiro_bp.get(f'{CRONOGRAMA_URL}/pdf')
@jwt_required()
def exportar_previsao_semanal(obra_id):
    if erro := _acesso_obra(obra_id):
        return erro
    try:
        de = parse_iso_date(request.args.get('de'), 'Data inicial', required=True)
        ate = parse_iso_date(request.args.get('ate'), 'Data final', required=True)
        if de > ate:
            return jsonify(erro='A data final deve ser igual ou posterior à data inicial.'), 400

        servicos, grupos = _previsoes_da_obra(obra_id)
        nome = db.session.get(Obra, obra_id).nome
        pdf = gerar_cronograma_financeiro_pdf(nome, servicos, grupos, de, ate)
    except ValueError as erro:
        return jsonify(erro=str(erro)), 400

    return _responder_pdf(pdf, f'cronograma-financeiro-{obra_id}-{de}-{ate}.pdf')


def _responder_pdf(pdf, nome):
    resposta = send_file(
        pdf, mimetype='application/pdf', as_attachment=True,
        download_name=nome, max_age=0,
    )
    resposta.cache_control.no_store = True
    return resposta


@cronograma_financeiro_bp.route(f'{CRONOGRAMA_URL}/servicos/<int:servico_id>', methods=['PUT', 'DELETE'])
@jwt_required()
def alterar_previsao_semanal(obra_id, servico_id):
    if erro := _acesso_obra(obra_id, bloquear=True):
        return erro
    # Serializa a criação, a edição e a remoção da previsão do mesmo serviço.
    servico = Servico.query.filter_by(obra_id=obra_id, id=servico_id).with_for_update().first()
    if servico is None:
        return jsonify(erro='Serviço não encontrado nesta obra.'), 404

    membro = db.session.get(CronogramaFinanceiroGrupoItem, servico_id)
    if membro:
        grupo = db.session.get(CronogramaFinanceiroGrupo, membro.grupo_id)
        if grupo and grupo.semana_inicio is not None:
            return jsonify(erro='Edite a previsão pelo grupo que já está programado.'), 409

    valores = _valores_dos_servicos(obra_id, [servico])[servico.id]
    plano = db.session.get(CronogramaFinanceiroServico, servico_id)
    if request.method == 'DELETE':
        if plano is not None:
            db.session.delete(plano)
            db.session.commit()
        return jsonify(_serializar(servico, None, valores))

    try:
        semana_inicio, valor = _validar_previsao(request.get_json(silent=True), valores['saldo_centavos'])
    except ValueError as erro:
        return jsonify(erro=str(erro)), 400

    if plano is None:
        plano = CronogramaFinanceiroServico(servico_id=servico_id)
        db.session.add(plano)
    plano.semana_inicio = semana_inicio
    plano.valor_semanal_centavos = valor
    resposta = _serializar(servico, plano, valores)
    db.session.commit()
    return jsonify(resposta)


@cronograma_financeiro_bp.post(f'{CRONOGRAMA_URL}/grupos')
@cronograma_financeiro_bp.route(f'{CRONOGRAMA_URL}/grupos/<int:grupo_id>', methods=['PUT', 'DELETE'])
@jwt_required()
def salvar_grupo(obra_id, grupo_id=None):
    if erro := _acesso_obra(obra_id, bloquear=True):
        return erro

    grupo = None
    if grupo_id is not None:
        grupo = CronogramaFinanceiroGrupo.query.filter_by(obra_id=obra_id, id=grupo_id).first()
        if grupo is None:
            return jsonify(erro='Grupo não encontrado nesta obra.'), 404
        if request.method == 'DELETE':
            db.session.delete(grupo)
            db.session.commit()
            return '', 204

    dados = request.get_json(silent=True)
    if not isinstance(dados, dict):
        return jsonify(erro='Informe o nome e os itens do grupo.'), 400
    nome = dados.get('nome')
    if not isinstance(nome, str) or not 0 < len(nome.strip()) <= 100:
        return jsonify(erro='Informe um nome de até 100 caracteres.'), 400
    ids = dados.get('servico_ids')
    if not isinstance(ids, list) or any(type(item) is not int or not 0 < item <= 2**31 - 1 for item in ids):
        return jsonify(erro='Selecione os itens da obra.'), 400
    ids = set(ids)
    if len(ids) < 2:
        return jsonify(erro='Selecione ao menos dois itens para agrupar.'), 400

    totais = _totais_dos_itens(obra_id, ids)
    if len(totais) != len(ids):
        return jsonify(erro='Selecione apenas itens da obra atual.'), 400
    membros = CronogramaFinanceiroGrupoItem.query.filter(CronogramaFinanceiroGrupoItem.servico_id.in_(ids)).all()
    if any(membro.grupo_id != grupo_id for membro in membros):
        return jsonify(erro='Algum item selecionado já pertence a outro grupo.'), 409

    if grupo is None:
        grupo = CronogramaFinanceiroGrupo(obra_id=obra_id)
        db.session.add(grupo)
    grupo.nome = nome.strip()
    existentes = {item.servico_id: item for item in membros}
    grupo.itens = [existentes.get(item) or CronogramaFinanceiroGrupoItem(servico_id=item) for item in sorted(ids)]
    db.session.flush()
    resposta = _serializar_grupo(grupo, totais)
    db.session.commit()
    return jsonify(resposta), 201 if grupo_id is None else 200


@cronograma_financeiro_bp.route(f'{CRONOGRAMA_URL}/grupos/<int:grupo_id>/previsao', methods=['PUT', 'DELETE'])
@jwt_required()
def alterar_previsao_grupo(obra_id, grupo_id):
    if erro := _acesso_obra(obra_id, bloquear=True):
        return erro
    grupo = CronogramaFinanceiroGrupo.query.filter_by(obra_id=obra_id, id=grupo_id).first()
    if grupo is None:
        return jsonify(erro='Grupo não encontrado nesta obra.'), 404

    totais = _totais_dos_itens(obra_id, [item.servico_id for item in grupo.itens])
    if request.method == 'PUT':
        try:
            inicio, valor = _validar_previsao(request.get_json(silent=True), sum(item['saldo_centavos'] for item in totais.values()))
        except ValueError as erro:
            return jsonify(erro=str(erro)), 400
    else:
        inicio, valor = None, None
    grupo.semana_inicio = inicio
    grupo.valor_semanal_centavos = valor
    resposta = _serializar_grupo(grupo, totais)
    db.session.commit()
    return jsonify(resposta)
