"""Blueprint /home — agregados para a tela inicial (seletor de módulos) e
para a home do módulo Obras. Todas as rotas exigem JWT.

/home/alertas junta pendências de pagamento (vencidas ou vencendo em breve)
das fontes do banco MAIN (módulo Obras) e do banco ADMIN (patrimônio, leitura
read-only via admin_read_service), respeitando os módulos permitidos do
usuário e o scoping por obra. Erros de validação sempre 400, nunca 422.
"""
import io
import logging
import re
import unicodedata
from datetime import date, datetime, timedelta

from flask import Blueprint, jsonify, make_response, request
from flask_jwt_extended import jwt_required

from calendar import monthrange

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.lib.units import cm
from reportlab.platypus import LongTable, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

from extensions import db
from models.obra import Obra
from models.lancamento import Lancamento
from models.boleto import Boleto
from models.parcela_individual import ParcelaIndividual
from models.pagamento_parcelado import PagamentoParcelado
from models.pagamento_futuro import PagamentoFuturo
from models.pagamento_servico import PagamentoServico
from models.servico import Servico
from services import admin_read_service
from services import get_current_user, user_tem_modulo
from services.almoxarifado_service import resumo_estoque
from utils import formatar_real

logger = logging.getLogger(__name__)

home_bp = Blueprint('home', __name__, url_prefix='/home')

DIAS_A_VENCER_DEFAULT = 3


def _obras_visiveis(user):
    """Map {id: nome} das obras ATIVAS que o usuário enxerga (nem arquivada,
    nem concluída — uma obra concluída para de gerar alerta de pendência,
    mesmo que ainda tenha algo em aberto no financeiro)."""
    query = Obra.query.filter(Obra.arquivada.isnot(True), Obra.concluida.isnot(True))
    if user.role not in ('master', 'administrador'):
        ids = [o.id for o in user.obras_permitidas]
        query = query.filter(Obra.id.in_(ids))
    return {o.id: o.nome for o in query.all()}


def _situacao(venc, hoje):
    if venc < hoje:
        return 'vencido'
    if venc == hoje:
        return 'vence_hoje'
    return 'a_vencer'


def _item(modulo, origem, descricao, valor, venc, hoje, origem_id=None, tipo=None):
    return {
        'modulo': modulo,
        'origem': origem,
        'origem_id': origem_id,
        'descricao': descricao,
        'valor': round(float(valor or 0), 2),
        'data_vencimento': venc.isoformat(),
        'situacao': _situacao(venc, hoje),
        'dias': (venc - hoje).days,
        # tipo orienta o frontend a abrir direto na aba certa da obra em vez
        # da home genérica: 'lancamento'|'parcela'|'boleto'|'pagamento_futuro'
        'tipo': tipo,
    }


def _pendencias_obras(user, corte, hoje):
    obras = _obras_visiveis(user)
    if not obras:
        return []
    ids = list(obras.keys())
    itens = []

    # Lançamentos a pagar
    lancs = (Lancamento.query
             .filter(Lancamento.obra_id.in_(ids),
                     Lancamento.status == 'A Pagar',
                     Lancamento.data_vencimento.isnot(None),
                     Lancamento.data_vencimento <= corte)
             .all())
    for l in lancs:
        restante = max((l.valor_total or 0) - (l.valor_pago or 0), 0) or (l.valor_total or 0)
        desc = l.descricao + (f' — {l.fornecedor}' if l.fornecedor else '')
        itens.append(_item('obras', obras.get(l.obra_id), desc, restante,
                           l.data_vencimento, hoje, l.obra_id, tipo='lancamento'))

    # Parcelas de pagamento parcelado (inclui parcelas de boleto a vencer)
    parcelas = (db.session.query(ParcelaIndividual, PagamentoParcelado)
                .join(PagamentoParcelado,
                      ParcelaIndividual.pagamento_parcelado_id == PagamentoParcelado.id)
                .filter(PagamentoParcelado.obra_id.in_(ids),
                        ParcelaIndividual.status.in_(['Previsto', 'Pendente']),
                        ParcelaIndividual.data_vencimento <= corte)
                .all())
    for p, pp in parcelas:
        desc = f'{pp.descricao} — parcela {p.numero_parcela}/{pp.numero_parcelas}'
        itens.append(_item('obras', obras.get(pp.obra_id), desc, p.valor_parcela,
                           p.data_vencimento, hoje, pp.obra_id, tipo='parcela'))

    # Boletos (Vencido explícito, ou Pendente com vencimento no corte)
    boletos = (Boleto.query
               .filter(Boleto.obra_id.in_(ids),
                       Boleto.status != 'Pago',
                       Boleto.data_vencimento <= corte)
               .all())
    for b in boletos:
        desc = 'Boleto ' + (b.descricao or b.beneficiario or 's/ descrição')
        itens.append(_item('obras', obras.get(b.obra_id), desc, b.valor,
                           b.data_vencimento, hoje, b.obra_id, tipo='boleto'))

    # Pagamentos futuros (cronograma)
    futuros = (PagamentoFuturo.query
               .filter(PagamentoFuturo.obra_id.in_(ids),
                       PagamentoFuturo.status == 'Previsto',
                       PagamentoFuturo.data_vencimento <= corte)
               .all())
    for f in futuros:
        desc = f.descricao + (f' — {f.fornecedor}' if f.fornecedor else '')
        itens.append(_item('obras', obras.get(f.obra_id), desc, f.valor,
                           f.data_vencimento, hoje, f.obra_id, tipo='pagamento_futuro'))

    return itens


def _pendencias_visiveis(user, corte, hoje):
    """Lista as pendências dos módulos liberados ao usuário.

    Esta é a fonte única do quadro "Atenção hoje" e da exportação em PDF.
    Mantê-los no mesmo caminho evita que o arquivo deixe de fora uma
    pendência que já está visível no dashboard principal.
    """
    pendencias = []
    aviso_admin = None

    if user_tem_modulo(user, 'obras'):
        pendencias.extend(_pendencias_obras(user, corte, hoje))

    if user_tem_modulo(user, 'admin'):
        itens_admin, aviso_admin = admin_read_service.listar_pendencias(corte)
        for it in itens_admin:
            venc = it['data_vencimento']
            pendencias.append(_item('admin', it['imovel_nome'], it['descricao'],
                                    it['valor'], venc, hoje, it['imovel_id']))

    # Vencidos primeiro (mais antigos no topo), depois por vencimento.
    pendencias.sort(key=lambda item: (
        item['situacao'] != 'vencido', item['data_vencimento'], item['modulo'], item['origem'] or '',
    ))
    return pendencias, aviso_admin


@home_bp.route('/alertas', methods=['GET'])
@jwt_required()
def alertas():
    """Pendências vencidas/a vencer dos módulos que o usuário acessa.

    ?dias=N controla a janela de "a vencer" (default 3, máx 60)."""
    try:
        user = get_current_user()
        if not user:
            return jsonify({"erro": "Usuário não encontrado"}), 401
        try:
            dias = min(max(int(request.args.get('dias', DIAS_A_VENCER_DEFAULT)), 0), 60)
        except (TypeError, ValueError):
            return jsonify({"erro": "dias inválido"}), 400

        hoje = date.today()
        corte = hoje + timedelta(days=dias)
        pendencias, aviso_admin = _pendencias_visiveis(user, corte, hoje)

        def _resumo(mod):
            do_mod = [p for p in pendencias if p['modulo'] == mod]
            vencidos = [p for p in do_mod if p['situacao'] == 'vencido']
            return {
                'qtd': len(do_mod),
                'vencidos': len(vencidos),
                'valor_total': round(sum(p['valor'] for p in do_mod), 2),
                'valor_vencido': round(sum(p['valor'] for p in vencidos), 2),
            }

        resumo = {'obras': _resumo('obras'), 'admin': _resumo('admin')}

        # SEM corte de quantidade: qualquer limite aqui (ex.: [:30] combinado,
        # ou até um corte por módulo) já causou contagem errada no frontend —
        # o card/badge de vencidos soma o array que a API devolve, então um
        # array truncado = número errado mostrado pro usuário. resumo já é
        # a contagem correta (calculada antes de qualquer corte); a lista
        # completa é a fonte de verdade tanto pra ela quanto pro detalhe.
        return jsonify({
            'pendencias': pendencias,
            'resumo': resumo,
            'aviso_admin': aviso_admin,
            'dias': dias,
        }), 200
    except Exception as e:
        logger.exception("Erro em GET /home/alertas")
        return jsonify({"erro": "Erro ao montar alertas"}), 500


@home_bp.route('/pendencias/export-pdf', methods=['GET'])
@jwt_required()
def export_pendencias_pdf():
    """PDF das pendências visíveis no dashboard principal.

    ?escopo=vencidas (só o que já venceu) ou todas (vencidas + a vencer até
    o fim do mês corrente) — default 'todas'. Reusa a mesma fonte de
    /home/alertas, então contempla Obras e Administração de acordo com as
    permissões do usuário."""
    try:
        escopo = request.args.get('escopo', 'todas')
        if escopo not in ('vencidas', 'todas'):
            return jsonify({"erro": "escopo inválido (use vencidas ou todas)"}), 400

        user = get_current_user()
        if not user:
            return jsonify({"erro": "Usuário não encontrado"}), 401
        if not (user_tem_modulo(user, 'obras') or user_tem_modulo(user, 'admin')):
            return jsonify({"erro": "Acesso negado: você não tem permissão para pendências."}), 403

        hoje = date.today()
        if escopo == 'todas':
            corte = date(hoje.year, hoje.month, monthrange(hoje.year, hoje.month)[1])
        else:
            corte = hoje

        itens, _ = _pendencias_visiveis(user, corte, hoje)
        if escopo == 'vencidas':
            itens = [i for i in itens if i['situacao'] == 'vencido']
        itens.sort(key=lambda item: (item['modulo'], item['origem'] or '', item['data_vencimento']))

        if not itens:
            return jsonify({"mensagem": "Nenhuma pendência encontrada para esse filtro"}), 200

        por_origem = {}
        for it in itens:
            chave = (it['modulo'], it['origem'] or 'Sem origem')
            por_origem.setdefault(chave, []).append(it)
        total_geral = sum(i['valor'] for i in itens)

        buffer = io.BytesIO()
        doc = SimpleDocTemplate(buffer, pagesize=A4, topMargin=2 * cm, bottomMargin=2 * cm,
                                leftMargin=2 * cm, rightMargin=2 * cm)
        elements = []
        styles = getSampleStyleSheet()
        gerado_em = datetime.now().strftime('%d/%m/%Y às %H:%M')

        def desenhar_rodape(canvas, documento):
            canvas.saveState()
            canvas.setFont('Helvetica', 8)
            canvas.setFillColor(colors.HexColor('#6B7280'))
            canvas.drawString(2 * cm, 1 * cm, f'Gerado em: {gerado_em}')
            canvas.drawRightString(A4[0] - 2 * cm, 1 * cm, f'Página {documento.page}')
            canvas.restoreState()

        titulo = ('Relatório de Pendências Vencidas' if escopo == 'vencidas'
                  else 'Relatório de Pendências (Vencidas + a Vencer no Mês)')
        elements.append(Paragraph(
            f"<b>{titulo}</b><br/><br/>Pendências: {len(itens)} | Origens: {len(por_origem)} — Total geral: {formatar_real(total_geral)}",
            styles['Title']))
        elements.append(Spacer(1, 0.8 * cm))

        _SIT_LABEL = {'vencido': lambda it: f"Vencido há {abs(it['dias'])}d",
                      'vence_hoje': lambda it: 'Vence hoje',
                      'a_vencer': lambda it: f"Vence em {it['dias']}d"}

        origens = list(por_origem.keys())
        for idx, (modulo, origem_nome) in enumerate(origens):
            origem_itens = por_origem[(modulo, origem_nome)]
            total_origem = sum(i['valor'] for i in origem_itens)
            tipo_origem = 'Obra' if modulo == 'obras' else 'Imóvel'
            elements.append(Paragraph(
                f"<b>{tipo_origem}: {origem_nome}</b> | Pendências: {len(origem_itens)} | Total: {formatar_real(total_origem)}", styles['Heading2']))
            elements.append(Spacer(1, 0.3 * cm))

            data = [['Vencimento', 'Situação', 'Descrição', 'Valor']]
            for it in origem_itens:
                venc = it['data_vencimento']
                venc_br = f"{venc[8:10]}/{venc[5:7]}/{venc[0:4]}"
                sit_fn = _SIT_LABEL.get(it['situacao'])
                data.append([
                    venc_br,
                    sit_fn(it) if sit_fn else it['situacao'],
                    (it['descricao'] or '')[:50],
                    formatar_real(it['valor']),
                ])
            data.append(['', '', 'SUBTOTAL', formatar_real(total_origem)])

            # LongTable divide listas extensas entre páginas sem perder linhas
            # e repete o cabeçalho em cada página do relatório.
            table = LongTable(data, colWidths=[2.5 * cm, 2.8 * cm, 8.2 * cm, 3 * cm], repeatRows=1)
            table.setStyle(TableStyle([
                ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#0061FC')),
                ('TEXTCOLOR', (0, 0), (-1, 0), colors.whitesmoke),
                ('ALIGN', (0, 0), (-1, 0), 'CENTER'),
                ('FONTNAME', (0, 0), (-1, 0), 'Helvetica-Bold'),
                ('FONTSIZE', (0, 0), (-1, 0), 10),
                ('BOTTOMPADDING', (0, 0), (-1, 0), 10),
                ('TOPPADDING', (0, 0), (-1, 0), 10),
                ('BACKGROUND', (0, 1), (-1, -2), colors.white),
                ('TEXTCOLOR', (0, 1), (-1, -1), colors.black),
                ('ALIGN', (0, 1), (-1, -1), 'LEFT'),
                ('ALIGN', (3, 1), (3, -1), 'RIGHT'),
                ('FONTNAME', (0, 1), (-1, -1), 'Helvetica'),
                ('FONTSIZE', (0, 1), (-1, -1), 8),
                ('GRID', (0, 0), (-1, -1), 1, colors.grey),
                ('ROWBACKGROUNDS', (0, 1), (-1, -2), [colors.white, colors.HexColor('#f8f9fa')]),
                ('BACKGROUND', (0, -1), (-1, -1), colors.HexColor('#0061FC')),
                ('TEXTCOLOR', (0, -1), (-1, -1), colors.whitesmoke),
                ('FONTNAME', (0, -1), (-1, -1), 'Helvetica-Bold'),
                ('FONTSIZE', (0, -1), (-1, -1), 10),
                ('ALIGN', (2, -1), (3, -1), 'RIGHT'),
            ]))
            elements.append(table)
            if idx < len(origens) - 1:
                elements.append(Spacer(1, 0.8 * cm))

        doc.build(elements, onFirstPage=desenhar_rodape, onLaterPages=desenhar_rodape)
        buffer.seek(0)
        pdf_data = buffer.read()
        buffer.close()

        response = make_response(pdf_data)
        response.headers['Content-Type'] = 'application/pdf'
        response.headers['Content-Disposition'] = (
            f'attachment; filename=pendencias_{escopo}_{hoje.isoformat()}.pdf')
        return response
    except Exception as e:
        logger.exception("Erro em GET /home/pendencias/export-pdf")
        return jsonify({"erro": "Erro ao gerar PDF"}), 500


def _classe_gasto(tipo):
    """Classifica o tipo do lançamento nas 5 categorias reais que existem em
    produção: Mão de Obra, Material, Equipamentos, Serviço, Despesa. Cada uma
    vira seu próprio total — nenhuma é forçada dentro de MO/Material (Serviço
    é misto mão-de-obra/logística e Despesa é majoritariamente material
    lançado errado na digitação; auditoria real mostrou que "adivinhar" um
    destino único distorce os totais em vez de corrigi-los)."""
    if tipo == 'Mão de Obra':
        return 'mo'
    if tipo == 'Material':
        return 'material'
    if tipo == 'Equipamentos':
        return 'equipamento'
    if tipo == 'Serviço':
        return 'servico'
    if tipo == 'Despesa':
        return 'despesa'
    return 'outros'


_ROTULOS_GASTOS_MES = {
    'alimentacao_mes': re.compile(
        r'\b(?:alimentacao|restaurantes?|refeicao|refeicoes|almocos?|jantar(?:es)?|marmitas?|lanches?|lanchonetes?)\b'
    ),
    'combustivel_mes': re.compile(r'\b(?:combustive(?:l|is)|abastecimentos?|gasolina|diesel|etanol)\b'),
}


def _rotulo_gasto_mes(tipo, descricao):
    # O lançamento de Obras guarda os rótulos no tipo ou na descrição.
    texto = unicodedata.normalize('NFKD', f'{tipo or ""} {descricao or ""}'.casefold())
    texto = ''.join(c for c in texto if not unicodedata.combining(c))
    return next((chave for chave, padrao in _ROTULOS_GASTOS_MES.items() if padrao.search(texto)), None)


@home_bp.route('/obras', methods=['GET'])
@jwt_required()
def home_obras():
    """Agregado da home do módulo Obras (?competencia=YYYY-MM, default mês atual).

    MO e material são TOTAIS ACUMULADOS da obra (pedido do usuário: "total
    gasto"); saídas e previsão a pagar são do mês. Fontes: lançamentos pagos,
    pagamentos de serviço e parcelas pagas (mesmas do /bi/historico-mensal).
    Previsão a pagar = tudo em aberto com vencimento até o fim do mês."""
    try:
        user = get_current_user()
        if not user:
            return jsonify({"erro": "Usuário não encontrado"}), 401
        if not user_tem_modulo(user, 'obras'):
            return jsonify({"erro": "Acesso negado: você não tem permissão para o módulo Obras."}), 403

        competencia = request.args.get('competencia') or date.today().strftime('%Y-%m')
        try:
            ano, mes = int(competencia[:4]), int(competencia[5:7])
            inicio = date(ano, mes, 1)
            fim = date(ano, mes, monthrange(ano, mes)[1])
        except Exception:
            return jsonify({"erro": "competencia inválida (use YYYY-MM)"}), 400

        obras_map = _obras_visiveis(user)
        ids = list(obras_map.keys())
        hoje = date.today()

        _ZERO_CATS = {'mo_total': 0.0, 'material_total': 0.0, 'equipamento_total': 0.0,
                      'servico_total': 0.0, 'despesa_total': 0.0, 'boleto_total': 0.0}
        por_obra = {oid: {**_ZERO_CATS, 'vencidos_qtd': 0, 'vencidos_valor': 0.0} for oid in ids}
        totais = dict(_ZERO_CATS)
        saidas_mes = 0.0
        gastos_mes = dict.fromkeys(_ROTULOS_GASTOS_MES, 0.0)
        _CAMPO_POR_CLASSE = {'mo': 'mo_total', 'material': 'material_total',
                             'equipamento': 'equipamento_total', 'servico': 'servico_total',
                             'despesa': 'despesa_total', 'boleto': 'boleto_total'}

        def _acumula_gasto_mes(tipo, descricao, valor):
            rotulo = _rotulo_gasto_mes(tipo, descricao)
            if rotulo:
                gastos_mes[rotulo] += valor

        def _acumula(obra_id, classe, valor, data_ref, *, tipo=None, descricao=None):
            nonlocal saidas_mes
            if data_ref and inicio <= data_ref <= fim:
                saidas_mes += valor
                if tipo or descricao:
                    _acumula_gasto_mes(tipo, descricao, valor)
            campo = _CAMPO_POR_CLASSE.get(classe)
            if campo:
                totais[campo] += valor
                por_obra[obra_id][campo] += valor

        if ids:
            # Lançamentos pagos (todos; data_ref = data ou vencimento — regra do BI).
            # Exclui os lançamentos-ESPELHO criados ao pagar parcela (padrão
            # "<desc> (Parcela X/Y)" em sid.marcar_parcela_paga) — a parcela é a
            # fonte canônica; somar os dois duplicaria as saídas.
            lancs = (Lancamento.query
                     .filter(Lancamento.obra_id.in_(ids), Lancamento.status == 'Pago',
                             ~Lancamento.descricao.like('%(Parcela %'))
                     .all())
            for l in lancs:
                _acumula(l.obra_id, _classe_gasto(l.tipo),
                         l.valor_pago or l.valor_total or 0,
                         l.data or l.data_vencimento, tipo=l.tipo, descricao=l.descricao)

            # O lançamento ainda aberto conta como gasto lançado no mês,
            # mas não altera o indicador de saídas (valores já pagos).
            lancs_abertos = Lancamento.query.filter(
                Lancamento.obra_id.in_(ids), Lancamento.status == 'A Pagar',
                Lancamento.data.between(inicio, fim),
                ~Lancamento.descricao.like('%(Parcela %'),
            ).all()
            for l in lancs_abertos:
                _acumula_gasto_mes(l.tipo, l.descricao, l.valor_total or 0)

            # O formulário guarda lançamentos a pagar como pagamentos futuros.
            # Depois da baixa, o lançamento pago acima é a fonte canônica.
            futuros_abertos = PagamentoFuturo.query.filter(
                PagamentoFuturo.obra_id.in_(ids),
                PagamentoFuturo.status.in_(('Previsto', 'Pendente')),
                PagamentoFuturo.data_vencimento.between(inicio, fim),
            ).all()
            for futuro in futuros_abertos:
                _acumula_gasto_mes(futuro.tipo, futuro.descricao, futuro.valor or 0)

            # Pagamentos de serviço
            pagtos = (db.session.query(PagamentoServico, Servico.obra_id)
                      .join(Servico, PagamentoServico.servico_id == Servico.id)
                      .filter(Servico.obra_id.in_(ids),
                              PagamentoServico.valor_pago > 0)
                      .all())
            for ps, obra_id in pagtos:
                classe = ('mo' if ps.tipo_pagamento == 'mao_de_obra'
                          else 'equipamento' if ps.tipo_pagamento == 'equipamento'
                          else 'material')
                _acumula(obra_id, classe, ps.valor_pago or 0, ps.data)

            # Parcelas pagas (split pelo segmento do parcelamento)
            parcelas_pagas = (db.session.query(ParcelaIndividual, PagamentoParcelado)
                              .join(PagamentoParcelado,
                                    ParcelaIndividual.pagamento_parcelado_id == PagamentoParcelado.id)
                              .filter(PagamentoParcelado.obra_id.in_(ids),
                                      ParcelaIndividual.status == 'Pago')
                              .all())
            for p, pp in parcelas_pagas:
                segmento = pp.segmento or 'Material'
                classe = ('mo' if segmento == 'Mão de Obra'
                          else 'equipamento' if segmento == 'Equipamento'
                          else 'material')
                _acumula(pp.obra_id, classe, p.valor_parcela or 0,
                         p.data_pagamento or p.data_vencimento, descricao=pp.descricao)

            # Boletos pagos — o modelo não tem um campo "tipo" (Mão de
            # Obra/Material/...) pra classificar, então viram sua própria
            # categoria em vez de forçar um destino adivinhado.
            boletos_pagos = (Boleto.query
                             .filter(Boleto.obra_id.in_(ids), Boleto.status == 'Pago')
                             .all())
            for b in boletos_pagos:
                _acumula(b.obra_id, 'boleto', b.valor or 0,
                         b.data_pagamento or b.data_vencimento)

        # Previsão a pagar: em aberto com vencimento até o fim do mês
        # (reusa as mesmas fontes do /home/alertas com corte = fim do mês)
        pendencias = _pendencias_obras(user, fim, hoje) if ids else []
        pendencias.sort(key=lambda x: (x['situacao'] != 'vencido', x['data_vencimento']))
        previsao_total = round(sum(p['valor'] for p in pendencias), 2)
        for p in pendencias:
            if p['situacao'] == 'vencido' and p['origem_id'] in por_obra:
                por_obra[p['origem_id']]['vencidos_qtd'] += 1
                por_obra[p['origem_id']]['vencidos_valor'] += p['valor']

        obras_out = []
        for oid, nome in obras_map.items():
            d = por_obra[oid]
            obras_out.append({
                'id': oid,
                'nome': nome,
                'mo_total': round(d['mo_total'], 2),
                'material_total': round(d['material_total'], 2),
                'equipamento_total': round(d['equipamento_total'], 2),
                'servico_total': round(d['servico_total'], 2),
                'despesa_total': round(d['despesa_total'], 2),
                'boleto_total': round(d['boleto_total'], 2),
                'vencidos_qtd': d['vencidos_qtd'],
                'vencidos_valor': round(d['vencidos_valor'], 2),
            })

        # O dashboard de Obras mostra o resumo físico/financeiro do estoque
        # apenas a quem também possui acesso ao Almoxarifado. Assim não há
        # vazamento de valores ou quantidades para perfis sem esse módulo.
        operacional = {'disponivel': False}
        if user_tem_modulo(user, 'almoxarifado'):
            resumo = resumo_estoque()
            operacional = {'disponivel': True}
            operacional.update({
                chave: resumo[chave] for chave in (
                    'quantidade_estoque', 'itens_com_estoque', 'valor_estoque',
                    'equipamentos_estoque', 'valor_equipamentos',
                    'locacoes_ativas', 'valor_locacao_mensal',
                    'locacoes_financeiro_pendente', 'locacoes_financeiro_pago',
                    'locacoes_financeiro_total',
                )
            })

        return jsonify({
            'competencia': competencia,
            'kpis': {
                'mo_total': round(totais['mo_total'], 2),
                'material_total': round(totais['material_total'], 2),
                'equipamento_total': round(totais['equipamento_total'], 2),
                'servico_total': round(totais['servico_total'], 2),
                'despesa_total': round(totais['despesa_total'], 2),
                'boleto_total': round(totais['boleto_total'], 2),
                'saidas_mes': round(saidas_mes, 2),
                **{chave: round(valor, 2) for chave, valor in gastos_mes.items()},
                'previsao_pagar': {'total': previsao_total, 'qtd': len(pendencias),
                                   'ate': fim.isoformat(), 'itens': pendencias},
            },
            'obras': obras_out,
            'operacional': operacional,
        }), 200
    except Exception as e:
        logger.exception("Erro em GET /home/obras")
        return jsonify({"erro": "Erro ao montar home de obras"}), 500
