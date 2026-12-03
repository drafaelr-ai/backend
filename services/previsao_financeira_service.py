from decimal import Decimal, ROUND_HALF_UP

from sqlalchemy import func

from extensions import db
from models.boleto import Boleto
from models.cronograma_financeiro_servico import CronogramaFinanceiroTitulo
from models.lancamento import Lancamento
from models.pagamento_futuro import PagamentoFuturo
from models.pagamento_parcelado import PagamentoParcelado
from models.pagamento_servico import PagamentoServico
from models.parcela_individual import ParcelaIndividual
from models.servico import Servico


def _centavos(valor, pago=0):
    total = Decimal(str(valor or 0))
    desconto = Decimal(str(pago or 0))
    if not total.is_finite() or not desconto.is_finite():
        return 0
    return int(max(0, ((total - desconto) * 100).to_integral_value(rounding=ROUND_HALF_UP)))


def titulos_em_aberto(obras):
    if not obras:
        return []

    planos = {(plano.tipo, plano.titulo_id, plano.obra_id): plano
              for plano in CronogramaFinanceiroTitulo.query.filter(CronogramaFinanceiroTitulo.obra_id.in_(obras))}
    titulos = []

    def adicionar(tipo, registro, saldo, nome, obra_id, fornecedor=None, codigo=None):
        if saldo <= 0:
            return
        plano = planos.get((tipo, registro.id, obra_id))
        vencimento = registro.data_vencimento
        data_prevista = (plano.data_prevista or vencimento) if plano else None
        titulos.append({
            'id': f'{tipo}:{registro.id}',
            'tipo': tipo,
            'titulo_id': registro.id,
            'nome': nome,
            'fornecedor': fornecedor,
            'obra_id': obra_id,
            'obra_nome': obras[obra_id],
            'total_centavos': saldo,
            'data_vencimento': vencimento.isoformat() if vencimento else None,
            'incluido': plano is not None,
            'data_prevista': data_prevista.isoformat() if data_prevista else None,
            '_codigo': ''.join(c for c in (codigo or '') if c in '0123456789'),
        })

    lancamentos = Lancamento.query.filter(
        Lancamento.obra_id.in_(obras), Lancamento.status == 'A Pagar',
        Lancamento.valor_total > func.coalesce(Lancamento.valor_pago, 0),
    )
    for lancamento in lancamentos:
        adicionar('lancamento', lancamento, _centavos(lancamento.valor_total, lancamento.valor_pago),
                  lancamento.descricao, lancamento.obra_id, lancamento.fornecedor)

    pagamentos = (db.session.query(PagamentoServico, Servico)
                  .join(Servico, PagamentoServico.servico_id == Servico.id)
                  .filter(Servico.obra_id.in_(obras),
                          PagamentoServico.status.in_(['A Pagar', 'Pendente', 'Previsto', 'Vencido']),
                          PagamentoServico.valor_total > func.coalesce(PagamentoServico.valor_pago, 0)))
    for pagamento, servico in pagamentos:
        adicionar('pagamento_servico', pagamento, _centavos(pagamento.valor_total, pagamento.valor_pago),
                  servico.nome, servico.obra_id, pagamento.fornecedor)

    boletos = Boleto.query.filter(Boleto.obra_id.in_(obras), Boleto.status.in_(['Pendente', 'Vencido']))
    for boleto in boletos:
        adicionar('boleto', boleto, _centavos(boleto.valor), boleto.descricao or 'Boleto',
                  boleto.obra_id, boleto.beneficiario, boleto.codigo_barras)

    parcelas = (db.session.query(ParcelaIndividual, PagamentoParcelado)
                .join(PagamentoParcelado, ParcelaIndividual.pagamento_parcelado_id == PagamentoParcelado.id)
                .filter(PagamentoParcelado.obra_id.in_(obras), PagamentoParcelado.status == 'Ativo',
                        ParcelaIndividual.status.in_(['Previsto', 'Pendente'])))
    for parcela, pagamento in parcelas:
        adicionar('parcela', parcela, _centavos(parcela.valor_parcela),
                  f'{pagamento.descricao} · Parcela {parcela.numero_parcela}/{pagamento.numero_parcelas}',
                  pagamento.obra_id, pagamento.fornecedor, parcela.codigo_barras)

    futuros = PagamentoFuturo.query.filter(
        PagamentoFuturo.obra_id.in_(obras), PagamentoFuturo.status.in_(['Previsto', 'Pendente', 'Vencido']),
    )
    for futuro in futuros:
        adicionar('pagamento_futuro', futuro, _centavos(futuro.valor), futuro.descricao,
                  futuro.obra_id, futuro.fornecedor, futuro.codigo_barras)

    vistos = set()
    resultado = []
    for titulo in sorted(titulos, key=lambda item: not item['incluido']):
        codigo = titulo.pop('_codigo')
        chave = (titulo['obra_id'], codigo)
        if len(codigo) in (44, 47, 48):
            if chave in vistos:
                continue
            vistos.add(chave)
        resultado.append(titulo)
    return sorted(resultado, key=lambda item: (item['data_vencimento'] or '9999-12-31', item['nome'], item['id']))
