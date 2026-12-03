from collections import defaultdict
from decimal import Decimal, ROUND_HALF_UP

from flask import Blueprint, jsonify, request, send_file
from flask_jwt_extended import jwt_required
from sqlalchemy import or_
from sqlalchemy.orm import selectinload

from extensions import db
from models.cronograma_financeiro_servico import (
    CronogramaFinanceiroGrupo,
    CronogramaFinanceiroGrupoItem,
    CronogramaFinanceiroDesembolso,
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
                'nome': f"{titulo['nome']} · {titulo['obra_nome']}" if len(obras) > 1 else titulo['nome'],
                'data': titulo['data_prevista'],
                'valor_centavos': titulo['total_centavos'],
            }
            for titulo in titulos_em_aberto(obras) if titulo['incluido'] and titulo['data_prevista']
        ]
        escopo = next(iter(obras.values())) if len(obras) == 1 else 'Todas as obras disponíveis'
        pdf = gerar_cronograma_financeiro_pdf(
            f'Lançamentos do Financeiro · {escopo}', titulos, de, ate, coluna_item='Lançamento',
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


def _aplicar_desembolsos(item, pagamentos, saldo):
    item['desembolsos'] = []
    restante = saldo
    for pagamento in pagamentos:
        efetivo = min(restante, pagamento.valor_centavos)
        restante -= efetivo
        item['desembolsos'].append({
            'id': pagamento.id,
            'data': pagamento.data.isoformat(),
            'valor_centavos': efetivo,
        })
    item['programado_centavos'] = saldo - restante
    item['residual_centavos'] = restante
    # Compatibilidade com a tela anterior durante a atualização do aplicativo.
    primeiro = item['desembolsos'][0] if item['desembolsos'] else None
    item['previsao'] = ({
        'semana_inicio': primeiro['data'], 'valor_semanal_centavos': primeiro['valor_centavos'],
    } if primeiro and primeiro['valor_centavos'] else None)


def _previsoes_da_obra(obra_id):
    servicos = Servico.query.filter_by(obra_id=obra_id).order_by(Servico.nome, Servico.id).all()
    totais = _valores_dos_servicos(obra_id, servicos)
    grupos = (CronogramaFinanceiroGrupo.query.filter_by(obra_id=obra_id)
              .options(selectinload(CronogramaFinanceiroGrupo.itens))
              .order_by(CronogramaFinanceiroGrupo.nome, CronogramaFinanceiroGrupo.id).all())
    por_servico, por_grupo = defaultdict(list), defaultdict(list)
    desembolsos = (CronogramaFinanceiroDesembolso.query.filter(or_(
        CronogramaFinanceiroDesembolso.servico_id.in_(totais),
        CronogramaFinanceiroDesembolso.grupo_id.in_([grupo.id for grupo in grupos]),
    )).order_by(CronogramaFinanceiroDesembolso.data, CronogramaFinanceiroDesembolso.id))
    for pagamento in desembolsos:
        if pagamento.servico_id is not None:
            por_servico[pagamento.servico_id].append(pagamento)
        else:
            por_grupo[pagamento.grupo_id].append(pagamento)

    itens = {servico.id: {'id': servico.id, 'nome': servico.nome, **totais[servico.id]} for servico in servicos}
    for item in itens.values():
        _aplicar_desembolsos(item, por_servico[item['id']], item['saldo_centavos'])

    grupos_serializados = []
    for grupo in grupos:
        ids = sorted(membro.servico_id for membro in grupo.itens if membro.servico_id in itens)
        membros = [itens[identificador] for identificador in ids]
        resumo = {
            'id': grupo.id, 'nome': grupo.nome, 'servico_ids': ids,
            **{campo: sum(membro[campo] for membro in membros)
               for campo in ('total_centavos', 'pago_centavos', 'saldo_centavos')},
        }
        _aplicar_desembolsos(resumo, por_grupo[grupo.id], sum(membro['residual_centavos'] for membro in membros))
        resumo['programado_nos_servicos_centavos'] = sum(membro['programado_centavos'] for membro in membros)
        grupos_serializados.append(resumo)
    return list(itens.values()), grupos_serializados


def _estado_da_obra(obra_id):
    servicos, grupos = _previsoes_da_obra(obra_id)
    return jsonify(servicos=servicos, grupos=grupos)


def _validar_desembolso(dados, limite):
    dia = parse_iso_date(dados.get('data'), 'Data do desembolso', required=True)
    valor = dados.get('valor_centavos')
    if type(valor) is not int or not 0 < valor <= min(limite, 2**53 - 1):
        raise ValueError('Informe um valor positivo até o saldo disponível para programar.')
    return dia, valor


def _encontrar_pagamento(itens, desembolso_id):
    for item in itens:
        for pagamento in item['desembolsos']:
            if pagamento['id'] == desembolso_id:
                return item, pagamento
    return None, None


def _atualizar_desembolso(item, dados, limite, atual=None):
    dia, valor = _validar_desembolso(dados, limite + (atual['valor_centavos'] if atual else 0))
    if any(pagamento['data'] == dia.isoformat() and (not atual or pagamento['id'] != atual['id'])
           for pagamento in item['desembolsos']):
        raise ValueError('Já há um desembolso deste item nessa data. Edite o lançamento existente.')

    if atual:
        registro = db.session.get(CronogramaFinanceiroDesembolso, atual['id'])
    else:
        vinculo = {'grupo_id' if 'servico_ids' in item else 'servico_id': item['id']}
        registro = CronogramaFinanceiroDesembolso(**vinculo)
        db.session.add(registro)
    registro.data = dia
    registro.valor_centavos = valor


def _limite_do_item(item, grupos):
    limite = item['residual_centavos']
    if 'servico_ids' not in item:
        grupo = next((grupo for grupo in grupos if item['id'] in grupo['servico_ids']), None)
        if grupo:
            limite = min(limite, grupo['residual_centavos'])
    return limite


@cronograma_financeiro_bp.post(f'{CRONOGRAMA_URL}/desembolsos')
@cronograma_financeiro_bp.route(f'{CRONOGRAMA_URL}/desembolsos/<int:desembolso_id>', methods=['PUT', 'DELETE'])
@jwt_required()
def salvar_desembolso(obra_id, desembolso_id=None):
    if erro := _acesso_obra(obra_id, bloquear=True):
        return erro
    servicos, grupos = _previsoes_da_obra(obra_id)
    atual = None
    dados = request.get_json(silent=True)
    if desembolso_id is not None:
        item, atual = _encontrar_pagamento(servicos + grupos, desembolso_id)
        if item is None:
            return jsonify(erro='Desembolso não encontrado nesta obra.'), 404
    else:
        if not isinstance(dados, dict) or type(dados.get('item_id')) is not int or dados.get('tipo') not in ('servico', 'grupo'):
            return jsonify(erro='Escolha o serviço ou grupo para programar.'), 400
        itens = grupos if dados['tipo'] == 'grupo' else servicos
        item = next((item for item in itens if item['id'] == dados['item_id']), None)
        if item is None:
            return jsonify(erro='Serviço ou grupo não encontrado nesta obra.'), 404

    if request.method == 'DELETE':
        db.session.delete(db.session.get(CronogramaFinanceiroDesembolso, desembolso_id))
    else:
        if not isinstance(dados, dict):
            return jsonify(erro='Informe a data e o valor do desembolso.'), 400
        try:
            _atualizar_desembolso(item, dados, _limite_do_item(item, grupos), atual)
        except ValueError as erro:
            return jsonify(erro=str(erro)), 400

    db.session.flush()
    resposta = _estado_da_obra(obra_id)
    db.session.commit()
    return resposta, 201 if desembolso_id is None else 200


@cronograma_financeiro_bp.get(CRONOGRAMA_URL)
@jwt_required()
def listar_previsao_semanal(obra_id):
    if erro := _acesso_obra(obra_id):
        return erro
    resposta = _estado_da_obra(obra_id)
    resposta.cache_control.no_store = True
    return resposta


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
        linhas = [
            {**pagamento, 'nome': item['nome']}
            for item in servicos + grupos for pagamento in item['desembolsos'] if pagamento['valor_centavos']
        ]
        pdf = gerar_cronograma_financeiro_pdf(nome, linhas, de, ate)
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
@cronograma_financeiro_bp.route(f'{CRONOGRAMA_URL}/grupos/<int:grupo_id>/previsao', methods=['PUT', 'DELETE'])
@jwt_required()
def alterar_desembolso_legado(obra_id, servico_id=None, grupo_id=None):
    if erro := _acesso_obra(obra_id, bloquear=True):
        return erro
    servicos, grupos = _previsoes_da_obra(obra_id)
    itens = grupos if grupo_id is not None else servicos
    item = next((item for item in itens if item['id'] == (grupo_id or servico_id)), None)
    if item is None:
        return jsonify(erro='Serviço ou grupo não encontrado nesta obra.'), 404
    if len(item['desembolsos']) > 1:
        return jsonify(erro='Atualize a página para editar os desembolsos separadamente.'), 409
    atual = next(iter(item['desembolsos']), None)
    if request.method == 'DELETE':
        if atual:
            db.session.delete(db.session.get(CronogramaFinanceiroDesembolso, atual['id']))
    else:
        dados = request.get_json(silent=True)
        if not isinstance(dados, dict):
            return jsonify(erro='Informe a data e o valor do desembolso.'), 400
        try:
            _atualizar_desembolso(
                item, {'data': dados.get('semana_inicio'), 'valor_centavos': dados.get('valor_semanal_centavos')},
                _limite_do_item(item, grupos), atual,
            )
        except ValueError as erro:
            return jsonify(erro=str(erro)), 400
    db.session.flush()
    servicos, grupos = _previsoes_da_obra(obra_id)
    resposta = next(item for item in (grupos if grupo_id is not None else servicos)
                    if item['id'] == (grupo_id or servico_id))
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

    servicos = Servico.query.filter(Servico.obra_id == obra_id, Servico.id.in_(ids)).count()
    if servicos != len(ids):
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
    _, grupos = _previsoes_da_obra(obra_id)
    resposta = next(item for item in grupos if item['id'] == grupo.id)
    db.session.commit()
    return jsonify(resposta), 201 if grupo_id is None else 200
