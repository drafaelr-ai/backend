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


class CronogramaFinanceiroGrupo(db.Model):
    __tablename__ = 'cronograma_financeiro_grupo'
    __table_args__ = (
        db.CheckConstraint(
            '(semana_inicio IS NULL AND valor_semanal_centavos IS NULL) OR '
            '(semana_inicio IS NOT NULL AND valor_semanal_centavos IS NOT NULL AND valor_semanal_centavos > 0)',
            name='ck_cronograma_financeiro_grupo_previsao',
        ),
    )

    id = db.Column(db.Integer, primary_key=True)
    obra_id = db.Column(db.Integer, db.ForeignKey('obra.id', ondelete='CASCADE'), nullable=False, index=True)
    nome = db.Column(db.String(100), nullable=False)
    semana_inicio = db.Column(db.Date)
    valor_semanal_centavos = db.Column(db.BigInteger)
    itens = db.relationship('CronogramaFinanceiroGrupoItem', cascade='all, delete-orphan')


class CronogramaFinanceiroGrupoItem(db.Model):
    __tablename__ = 'cronograma_financeiro_grupo_item'

    servico_id = db.Column(db.Integer, db.ForeignKey('servico.id', ondelete='CASCADE'), primary_key=True)
    grupo_id = db.Column(
        db.Integer, db.ForeignKey('cronograma_financeiro_grupo.id', ondelete='CASCADE'), nullable=False, index=True,
    )


class CronogramaFinanceiroTitulo(db.Model):
    __tablename__ = 'cronograma_financeiro_titulo'

    tipo = db.Column(db.String(24), primary_key=True)
    titulo_id = db.Column(db.Integer, primary_key=True)
    obra_id = db.Column(db.Integer, db.ForeignKey('obra.id', ondelete='CASCADE'), nullable=False, index=True)
    # Quando vazia, a previsão acompanha o vencimento da origem.
    data_prevista = db.Column(db.Date, nullable=True)


class CronogramaFinanceiroDesembolso(db.Model):
    __tablename__ = 'cronograma_financeiro_desembolso'
    __table_args__ = (
        db.CheckConstraint('(servico_id IS NULL) <> (grupo_id IS NULL)', name='ck_cronograma_desembolso_item'),
        db.CheckConstraint('valor_centavos > 0', name='ck_cronograma_desembolso_valor'),
        db.UniqueConstraint('servico_id', 'data', name='uq_cronograma_desembolso_servico_data'),
        db.UniqueConstraint('grupo_id', 'data', name='uq_cronograma_desembolso_grupo_data'),
    )

    id = db.Column(db.Integer, primary_key=True)
    servico_id = db.Column(db.Integer, db.ForeignKey('servico.id', ondelete='CASCADE'))
    grupo_id = db.Column(db.Integer, db.ForeignKey('cronograma_financeiro_grupo.id', ondelete='CASCADE'))
    data = db.Column(db.Date, nullable=False)
    valor_centavos = db.Column(db.BigInteger, nullable=False)
