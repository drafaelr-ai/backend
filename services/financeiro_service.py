"""Consolida os valores efetivamente pagos de uma obra.

Cada fonte financeira e somada uma unica vez. Parcelas sao canonicas em
``parcela_individual``; por isso os lancamentos-espelho criados por versoes
antigas do fluxo parcelado ficam fora do total.
"""

from decimal import Decimal

from sqlalchemy import func

from extensions import db
from models.boleto import Boleto
from models.lancamento import Lancamento
from models.orcamento_eng_etapa import OrcamentoEngEtapa
from models.orcamento_eng_item import OrcamentoEngItem
from models.pagamento_futuro import PagamentoFuturo
from models.pagamento_parcelado import PagamentoParcelado
from models.pagamento_servico import PagamentoServico
from models.parcela_individual import ParcelaIndividual
from models.servico import Servico


def _fontes_pagas_obra(obra_id):
    lancamentos = db.session.query(Lancamento).filter(
        Lancamento.obra_id == obra_id,
        ~func.coalesce(Lancamento.descricao, '').like('%(Parcela %'),
    )
    pagamentos_servico = db.session.query(PagamentoServico).join(
        Servico, PagamentoServico.servico_id == Servico.id
    ).filter(Servico.obra_id == obra_id)
    parcelas = db.session.query(ParcelaIndividual).join(
        PagamentoParcelado,
        ParcelaIndividual.pagamento_parcelado_id == PagamentoParcelado.id,
    ).filter(PagamentoParcelado.obra_id == obra_id, ParcelaIndividual.status == 'Pago')
    boletos = db.session.query(Boleto).filter(Boleto.obra_id == obra_id, Boleto.status == 'Pago')
    # O fluxo atual baixa o pagamento futuro em outra tabela. Os registros
    # legados que permaneceram como Pago continuam valendo.
    futuros = db.session.query(PagamentoFuturo).filter(
        PagamentoFuturo.obra_id == obra_id, PagamentoFuturo.status == 'Pago',
    )
    return [
        ('lancamentos', lancamentos, Lancamento.valor_pago, Lancamento.servico_id, Lancamento.orcamento_item_id),
        ('pagamentos_servico', pagamentos_servico, PagamentoServico.valor_pago,
         PagamentoServico.servico_id, PagamentoServico.orcamento_item_id),
        ('parcelas', parcelas, ParcelaIndividual.valor_parcela,
         PagamentoParcelado.servico_id, PagamentoParcelado.orcamento_item_id),
        ('boletos', boletos, Boleto.valor, Boleto.vinculado_servico_id, Boleto.orcamento_item_id),
        ('pagamentos_futuros_legados', futuros, PagamentoFuturo.valor,
         PagamentoFuturo.servico_id, PagamentoFuturo.orcamento_item_id),
    ]


def calcular_totais_pagos_obra(obra_id):
    """Retorna a composição canônica do total pago, sem duplicar parcelas."""
    fontes = {
        nome: float(consulta.with_entities(func.sum(valor)).scalar() or 0)
        for nome, consulta, valor, _, _ in _fontes_pagas_obra(obra_id)
    }
    return {**fontes, 'total': sum(fontes.values())}


def calcular_totais_pagos_por_servico(obra_id, servico_ids):
    if not servico_ids:
        return {}

    itens = (db.session.query(OrcamentoEngItem.id, OrcamentoEngItem.servico_id)
             .join(OrcamentoEngEtapa, OrcamentoEngEtapa.id == OrcamentoEngItem.etapa_id)
             .join(Servico, Servico.id == OrcamentoEngItem.servico_id)
             .filter(OrcamentoEngEtapa.obra_id == obra_id, Servico.obra_id == obra_id)
             .subquery())
    totais = {}
    for _, consulta, valor, servico_id, orcamento_item_id in _fontes_pagas_obra(obra_id):
        # O item alocado tem prioridade. O vínculo direto cobre os registros
        # sem alocação em item do orçamento.
        destino = func.coalesce(itens.c.servico_id, servico_id)
        linhas = (consulta.outerjoin(itens, itens.c.id == orcamento_item_id)
                  .with_entities(destino, func.sum(valor))
                  .filter(destino.in_(servico_ids))
                  .group_by(destino))
        for identificador, pago in linhas:
            valor_pago = Decimal(str(pago or 0))
            if valor_pago.is_finite():
                totais[identificador] = totais.get(identificador, Decimal(0)) + valor_pago
    return totais
