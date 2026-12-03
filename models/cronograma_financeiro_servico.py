from extensions import db


class CronogramaFinanceiroServico(db.Model):
    __tablename__ = 'cronograma_financeiro_servico'
    __table_args__ = (
        db.CheckConstraint('valor_semanal_centavos > 0', name='ck_cronograma_financeiro_valor'),
    )

    servico_id = db.Column(
        db.Integer, db.ForeignKey('servico.id', ondelete='CASCADE'), primary_key=True,
    )
    semana_inicio = db.Column(db.Date, nullable=False)
    valor_semanal_centavos = db.Column(db.BigInteger, nullable=False)
