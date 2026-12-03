from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal
from io import BytesIO
from xml.sax.saxutils import escape

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import cm
from reportlab.platypus import LongTable, Paragraph, SimpleDocTemplate, Spacer, TableStyle

from utils import formatar_real


LIMITE_LINHAS_PDF = 10000


def _periodo_por_semana(servicos, grupos, de, ate):
    grupos_programados = [grupo for grupo in grupos if grupo['previsao']]
    ids_agrupados = {id_item for grupo in grupos_programados for id_item in grupo['servico_ids']}
    itens = grupos_programados + [servico for servico in servicos if servico['id'] not in ids_agrupados]
    planos = [(item, date.fromisoformat(item['previsao']['semana_inicio']), saldo)
              for item in itens if item['previsao']
              if (saldo := item.get('saldo_centavos', item['total_centavos'])) > 0]
    if not planos:
        return []

    primeira_data = min(inicio for _, inicio, _ in planos)
    primeira_semana = primeira_data - timedelta(days=primeira_data.weekday())
    semanas = defaultdict(list)
    total_linhas = 0
    for item, inicio, total in planos:
        semanal = item['previsao']['valor_semanal_centavos']
        primeiro = max(0, ((de - inicio).days + 6) // 7)
        ultimo = min((total - 1) // semanal, (ate - inicio).days // 7)
        total_linhas += max(0, ultimo - primeiro + 1)
        if total_linhas > LIMITE_LINHAS_PDF:
            raise ValueError('O período tem desembolsos demais para um PDF. Selecione um intervalo menor.')
        for indice in range(primeiro, ultimo + 1):
            dia = inicio + timedelta(weeks=indice)
            segunda = dia - timedelta(days=dia.weekday())
            semanas[segunda].append((dia, item['nome'], min(semanal, total - indice * semanal)))

    return [(((segunda - primeira_semana).days // 7) + 1, segunda, sorted(itens))
            for segunda, itens in sorted(semanas.items())]


def gerar_cronograma_financeiro_pdf(nome_obra, servicos, grupos, de, ate, coluna_item='Serviço ou grupo'):
    semanas = _periodo_por_semana(servicos, grupos, de, ate)
    total = sum(valor for _, _, itens in semanas for _, _, valor in itens)
    buffer = BytesIO()
    doc = SimpleDocTemplate(
        buffer, pagesize=A4, title='Cronograma financeiro', author='Obraly',
        leftMargin=1.8 * cm, rightMargin=1.8 * cm, topMargin=1.8 * cm, bottomMargin=1.8 * cm,
    )
    verde = colors.HexColor('#25564F')
    suave = colors.HexColor('#EAF0EC')
    texto = colors.HexColor('#25313B')
    mutado = colors.HexColor('#55636C')
    estilos = getSampleStyleSheet()
    titulo = ParagraphStyle('CronogramaTitulo', parent=estilos['Heading1'], textColor=verde, spaceAfter=9)
    corpo = ParagraphStyle('CronogramaCorpo', parent=estilos['Normal'], textColor=texto, leading=14)
    celula = ParagraphStyle('CronogramaCelula', parent=corpo, fontSize=9, leading=12)
    formata_data = lambda dia: f'{dia.day:02d}/{dia.month:02d}/{dia.year:04d}'
    moeda = lambda centavos: formatar_real(Decimal(centavos) / 100)

    elementos = [
        Paragraph('Cronograma financeiro', titulo),
        Paragraph(f'<b>{escape(nome_obra)}</b>', corpo),
        Paragraph(f'Período de {formata_data(de)} a {formata_data(ate)}', corpo),
        Spacer(1, 7),
        Paragraph(f'<b>Total previsto no período: {moeda(total)}</b>', corpo),
        Spacer(1, 13),
    ]
    if not semanas:
        elementos.append(Paragraph('Sem desembolsos programados no período.', corpo))
    for numero, segunda, itens in semanas:
        domingo = segunda + timedelta(days=min(6, (date.max - segunda).days))
        rotulo = f'Semana {numero}  |  {formata_data(segunda)} a {formata_data(domingo)}'
        linhas = [[rotulo, '', ''], ['Data', coluna_item, 'Valor previsto']]
        linhas.extend([formata_data(dia), Paragraph(escape(nome), celula), moeda(valor)] for dia, nome, valor in itens)
        linhas.append(['', 'Total da semana no período', moeda(sum(valor for _, _, valor in itens))])

        tabela = LongTable(linhas, repeatRows=2, colWidths=[doc.width * 0.17, doc.width * 0.59, doc.width * 0.24])
        tabela.setStyle(TableStyle([
            ('SPAN', (0, 0), (-1, 0)),
            ('FONTNAME', (0, 0), (-1, 1), 'Helvetica-Bold'),
            ('FONTNAME', (0, -1), (-1, -1), 'Helvetica-Bold'),
            ('FONTSIZE', (0, 0), (-1, -1), 9),
            ('FONTSIZE', (0, 0), (-1, 0), 11),
            ('VALIGN', (0, 0), (-1, -1), 'TOP'),
            ('TEXTCOLOR', (0, 0), (-1, -1), texto),
            ('TEXTCOLOR', (0, 0), (-1, 0), colors.white),
            ('BACKGROUND', (0, 0), (-1, 0), verde),
            ('BACKGROUND', (0, 1), (-1, 1), suave),
            ('BACKGROUND', (0, -1), (-1, -1), suave),
            ('ROWBACKGROUNDS', (0, 2), (-1, -2), [colors.white, colors.HexColor('#F6F8F7')]),
            ('ALIGN', (2, 1), (2, -1), 'RIGHT'),
            ('TOPPADDING', (0, 0), (-1, -1), 6),
            ('BOTTOMPADDING', (0, 0), (-1, -1), 6),
        ]))
        elementos.extend([tabela, Spacer(1, 13)])

    def rodape(canvas, documento):
        canvas.saveState()
        canvas.setFont('Helvetica', 8)
        canvas.setFillColor(mutado)
        canvas.drawString(doc.leftMargin, 1 * cm, 'Obraly  |  Previsão de desembolso')
        canvas.drawRightString(A4[0] - doc.rightMargin, 1 * cm, f'Página {documento.page}')
        canvas.restoreState()

    doc.build(elementos, onFirstPage=rodape, onLaterPages=rodape)
    buffer.seek(0)
    return buffer
