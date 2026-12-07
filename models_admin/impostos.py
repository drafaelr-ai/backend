import re
import unicodedata


PADROES_EMPRESAS = {
    'construtora': r'\bconstrutora\b',
    'holding': r'\bholding\b',
    'boa_estadia': r'\bboa estadia\b',
}


def eh_conta_impostos(tipo, nome):
    return tipo == 'geral' and (nome or '').strip().casefold() == 'impostos'


def inferir_empresa(descricao):
    texto = unicodedata.normalize('NFKD', descricao.casefold())
    texto = ' '.join(re.findall(r'[a-z0-9]+', ''.join(c for c in texto if not unicodedata.combining(c))))
    correspondencias = [empresa for empresa, padrao in PADROES_EMPRESAS.items() if re.search(padrao, texto)]
    return correspondencias[0] if len(correspondencias) == 1 else None
