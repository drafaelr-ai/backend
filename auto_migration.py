"""Startup auto-migration — runs once on container boot to ensure schema is up-to-date.

All operations are idempotent (IF NOT EXISTS / column checks). Safe to run on every
cold start. No models or Flask app required — uses psycopg2 directly.
"""
import os
import logging
import traceback

from config import _build_database_url

logger = logging.getLogger(__name__)

# Chave fixa do advisory lock que serializa a migration entre processos.
# Por que existe: o Dockerfile sobe `gunicorn --workers 2` sem `--preload`,
# então cada worker importa app.py por conta própria e esta função roda em
# DOIS processos ao mesmo tempo a cada boot. Medido com gunicorn e Postgres
# reais: o banner da migration aparece duas vezes, de PIDs diferentes.
#
# Hoje não quebra, mas por acidente: o processo perdedor fica bloqueado num
# ALTER TABLE alheio antes de chegar nos trechos sensíveis. Isolando um bloco
# novo de CREATE TABLE + sequence, a corrida quebra com
# "duplicate key value violates unique constraint pg_class_relname_nsp_index"
# — o IF NOT EXISTS do perdedor não vê a tabela não-commitada do vencedor.
#
# Com o lock, o segundo processo ESPERA (não pula): ele precisa que a migration
# esteja pronta antes de começar a servir requisição. Depois disso a DDL dele
# é idempotente e passa voando.
_LOCK_MIGRATION = 728194055

# A espera pelo lock é limitada para ficar abaixo do --wait-timeout 300 do
# `flyctl deploy`: se passar disso, o deploy falha com o health check vermelho,
# que é o resultado certo — migration travada precisa de gente olhando.
_LOCK_ESPERA = '240s'


def run_auto_migration():
    """Executa migration automaticamente no startup"""
    logger.info("=" * 70)
    logger.info("🔧 AUTO-MIGRATION: Corrigindo estrutura do banco...")
    logger.info("=" * 70)

    conn = None
    try:
        import psycopg2

        db_password = os.environ.get('DB_PASSWORD')
        if not db_password:
            logger.warning("⚠️ DB_PASSWORD não encontrada, pulando migration")
            return

        url = _build_database_url()

        conn = psycopg2.connect(url)
        cur = conn.cursor()

        # Serializa com o outro worker antes de qualquer DDL. O lock é de
        # sessão: se este processo morrer, o Postgres o devolve sozinho.
        cur.execute("SET statement_timeout = %s;", (_LOCK_ESPERA,))
        cur.execute("SELECT pg_advisory_lock(%s);", (_LOCK_MIGRATION,))
        logger.info("auto_migration: lock de migration adquirido")

        cur.execute("SET statement_timeout = '900s';")

        # 1. Verificar colunas em pagamento_futuro
        cur.execute("SELECT column_name FROM information_schema.columns WHERE table_name = 'pagamento_futuro' AND column_name = 'servico_id';")
        if not cur.fetchone():
            cur.execute("ALTER TABLE pagamento_futuro ADD COLUMN servico_id INTEGER;")
            logger.info("✅ Coluna servico_id adicionada")
        cur.execute("SELECT column_name FROM information_schema.columns WHERE table_name = 'pagamento_futuro' AND column_name = 'tipo';")
        if not cur.fetchone():
            cur.execute("ALTER TABLE pagamento_futuro ADD COLUMN tipo VARCHAR(50);")
            logger.info("✅ Coluna tipo adicionada")
        cur.execute("SELECT column_name FROM information_schema.columns WHERE table_name = 'pagamento_futuro' AND column_name = 'codigo_barras';")
        if not cur.fetchone():
            cur.execute("ALTER TABLE pagamento_futuro ADD COLUMN codigo_barras VARCHAR(100);")
            logger.info("✅ Coluna codigo_barras adicionada em pagamento_futuro")
        # 2. Verificar coluna segmento em pagamento_parcelado_v2
        cur.execute("SELECT column_name FROM information_schema.columns WHERE table_name = 'pagamento_parcelado_v2' AND column_name = 'segmento';")
        if not cur.fetchone():
            cur.execute("ALTER TABLE pagamento_parcelado_v2 ADD COLUMN segmento VARCHAR(50) DEFAULT 'Material';")
            logger.info("✅ Coluna segmento adicionada")

        # 2.5 NOVO: Adicionar campos de pagamento na tabela orcamento
        cur.execute("SELECT column_name FROM information_schema.columns WHERE table_name = 'orcamento' AND column_name = 'data_vencimento';")
        if not cur.fetchone():
            cur.execute("ALTER TABLE orcamento ADD COLUMN data_vencimento DATE;")
            logger.info("✅ Coluna data_vencimento adicionada em orcamento")
        cur.execute("SELECT column_name FROM information_schema.columns WHERE table_name = 'orcamento' AND column_name = 'numero_parcelas';")
        if not cur.fetchone():
            cur.execute("ALTER TABLE orcamento ADD COLUMN numero_parcelas INTEGER DEFAULT 1;")
            logger.info("✅ Coluna numero_parcelas adicionada em orcamento")
        cur.execute("SELECT column_name FROM information_schema.columns WHERE table_name = 'orcamento' AND column_name = 'periodicidade';")
        if not cur.fetchone():
            cur.execute("ALTER TABLE orcamento ADD COLUMN periodicidade VARCHAR(20) DEFAULT 'Mensal';")
            logger.info("✅ Coluna periodicidade adicionada em orcamento")

        # 2.6 NOVO: Adicionar coluna concluida na tabela obra
        cur.execute("SELECT column_name FROM information_schema.columns WHERE table_name = 'obra' AND column_name = 'concluida';")
        if not cur.fetchone():
            cur.execute("ALTER TABLE obra ADD COLUMN concluida BOOLEAN DEFAULT FALSE;")
            logger.info("✅ Coluna concluida adicionada em obra")

        # 2.7 Adicionar coluna arquivada na tabela obra
        cur.execute("SELECT column_name FROM information_schema.columns WHERE table_name = 'obra' AND column_name = 'arquivada';")
        if not cur.fetchone():
            cur.execute("ALTER TABLE obra ADD COLUMN arquivada BOOLEAN NOT NULL DEFAULT FALSE;")
            logger.info("✅ Coluna arquivada adicionada em obra")

        # =================================================================
        # 3. CORREÇÃO DO ERRO DE FOREIGN KEY (CRÍTICO)
        # Verificar se a tabela parcela_individual existe E se a FK está correta
        # =================================================================
        logger.debug("🔄 Verificando tabela parcela_individual...")

        # Verificar se a tabela existe
        cur.execute("SELECT to_regclass('public.parcela_individual');")
        tabela_existe = cur.fetchone()[0]

        if not tabela_existe:
            # Tabela não existe, criar
            logger.info("📝 Criando tabela parcela_individual...")
            cur.execute("""
                CREATE TABLE parcela_individual (
                    id SERIAL PRIMARY KEY,
                    pagamento_parcelado_id INTEGER NOT NULL,
                    numero_parcela INTEGER NOT NULL,
                    valor_parcela FLOAT NOT NULL,
                    data_vencimento DATE NOT NULL,
                    status VARCHAR(20) DEFAULT 'Previsto',
                    data_pagamento DATE,
                    forma_pagamento VARCHAR(50),
                    observacao VARCHAR(255),
                    CONSTRAINT fk_pagamento_parcelado_v2
                        FOREIGN KEY(pagamento_parcelado_id)
                        REFERENCES pagamento_parcelado_v2(id)
                        ON DELETE CASCADE
                );
            """)
            logger.info("✅ Tabela parcela_individual criada!")
        else:
            # Tabela existe, verificar se FK está correta
            cur.execute("""
                SELECT ccu.table_name
                FROM information_schema.table_constraints tc
                JOIN information_schema.constraint_column_usage ccu
                    ON tc.constraint_name = ccu.constraint_name
                WHERE tc.table_name = 'parcela_individual'
                AND tc.constraint_type = 'FOREIGN KEY'
                AND ccu.column_name = 'id';
            """)
            fk_result = cur.fetchone()
            fk_table = fk_result[0] if fk_result else None

            if fk_table == 'pagamento_parcelado_v2':
                logger.info("✅ Tabela parcela_individual já existe com FK correta")
            else:
                logger.warning(f"⚠️ FK atual aponta para: {fk_table}")
                logger.warning("⚠️ NÃO vamos dropar a tabela para preservar dados")
                logger.warning("⚠️ Se houver problemas de FK, corrija manualmente")

        # 4. Alterar comprovante_url para TEXT (suportar base64 grande)
        logger.debug("🔄 Verificando coluna comprovante_url...")
        cur.execute("""
            SELECT data_type FROM information_schema.columns
            WHERE table_name = 'movimentacao_caixa' AND column_name = 'comprovante_url';
        """)
        result = cur.fetchone()
        if result and result[0] != 'text':
            logger.info("📝 Alterando comprovante_url para TEXT...")
            cur.execute("ALTER TABLE movimentacao_caixa ALTER COLUMN comprovante_url TYPE TEXT;")
            logger.info("✅ Coluna comprovante_url alterada para TEXT!")

        # 5. Remover FK constraints problemáticas em criado_por (para permitir exclusão de usuários)
        logger.info("🔄 Removendo FK constraints em criado_por...")
        fk_constraints_to_drop = [
            ("diario_obra", "diario_obra_criado_por_fkey"),
            ("movimentacao_caixa", "movimentacao_caixa_criado_por_fkey"),
            ("fechamento_caixa", "fechamento_caixa_fechado_por_fkey"),
        ]
        for table, constraint in fk_constraints_to_drop:
            try:
                cur.execute(f"ALTER TABLE {table} DROP CONSTRAINT IF EXISTS {constraint};")
                logger.info(f"   ✅ Constraint {constraint} removida (ou não existia)")
            except Exception as e:
                logger.exception(f"   ⚠️ {constraint}: {str(e)[:50]}")

        # 6. Criar tabela de boletos (Gestão de Boletos)
        logger.debug("🔄 Verificando tabela boleto...")
        cur.execute("SELECT to_regclass('public.boleto');")
        if not cur.fetchone()[0]:
            logger.info("📝 Criando tabela boleto...")
            cur.execute("""
                CREATE TABLE boleto (
                    id SERIAL PRIMARY KEY,
                    obra_id INTEGER NOT NULL REFERENCES obra(id) ON DELETE CASCADE,
                    usuario_id INTEGER REFERENCES "user"(id) ON DELETE SET NULL,

                    -- Dados do boleto
                    codigo_barras VARCHAR(60),
                    descricao VARCHAR(255),
                    beneficiario VARCHAR(255),
                    valor DECIMAL(12,2),
                    data_vencimento DATE NOT NULL,

                    -- Controle
                    status VARCHAR(20) DEFAULT 'Pendente',
                    data_pagamento DATE,
                    vinculado_servico_id INTEGER,

                    -- Arquivo PDF
                    arquivo_nome VARCHAR(255),
                    arquivo_path VARCHAR(500),
                    arquivo_pdf TEXT,

                    -- Alertas enviados
                    alerta_7dias BOOLEAN DEFAULT FALSE,
                    alerta_3dias BOOLEAN DEFAULT FALSE,
                    alerta_hoje BOOLEAN DEFAULT FALSE,
                    alerta_vencido BOOLEAN DEFAULT FALSE,

                    -- Timestamps
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );

                CREATE INDEX idx_boleto_obra ON boleto(obra_id);
                CREATE INDEX idx_boleto_vencimento ON boleto(data_vencimento);
                CREATE INDEX idx_boleto_status ON boleto(status);
            """)
            logger.info("✅ Tabela boleto criada!")
        else:
            logger.info("   ℹ️ Tabela boleto já existe")

        # =================================================================
        # MÓDULO ORÇAMENTO DE ENGENHARIA - NOVAS TABELAS E CAMPOS
        # =================================================================
        logger.debug("🔄 Verificando estrutura do módulo de Orçamento de Engenharia...")

        # 1. Adicionar campos bdi e area na tabela obra
        cur.execute("SELECT column_name FROM information_schema.columns WHERE table_name = 'obra' AND column_name = 'bdi';")
        if not cur.fetchone():
            cur.execute("ALTER TABLE obra ADD COLUMN bdi FLOAT DEFAULT 0;")
            logger.info("✅ Coluna bdi adicionada em obra")

        cur.execute("SELECT column_name FROM information_schema.columns WHERE table_name = 'obra' AND column_name = 'area';")
        if not cur.fetchone():
            cur.execute("ALTER TABLE obra ADD COLUMN area FLOAT;")
            logger.info("✅ Coluna area adicionada em obra")

        # 2. Criar tabela servico_base (base de referência tipo SINAPI)
        cur.execute("SELECT to_regclass('public.servico_base');")
        if not cur.fetchone()[0]:
            cur.execute("""
                CREATE TABLE servico_base (
                    id SERIAL PRIMARY KEY,
                    categoria VARCHAR(100) NOT NULL,
                    codigo_ref VARCHAR(50),
                    descricao VARCHAR(500) NOT NULL,
                    unidade VARCHAR(20) NOT NULL,
                    tipo_composicao VARCHAR(20) DEFAULT 'separado',
                    preco_mao_obra FLOAT,
                    preco_material FLOAT,
                    preco_unitario FLOAT,
                    rateio_mo FLOAT DEFAULT 50,
                    rateio_mat FLOAT DEFAULT 50,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );
                CREATE INDEX idx_servico_base_categoria ON servico_base(categoria);
                CREATE INDEX idx_servico_base_descricao ON servico_base(descricao);
            """)
            logger.info("✅ Tabela servico_base criada!")
        else:
            logger.info("   ℹ️ Tabela servico_base já existe")

        # 3. Criar tabela servico_usuario (biblioteca do usuário)
        cur.execute("SELECT to_regclass('public.servico_usuario');")
        if not cur.fetchone()[0]:
            cur.execute("""
                CREATE TABLE servico_usuario (
                    id SERIAL PRIMARY KEY,
                    user_id INTEGER NOT NULL,
                    categoria VARCHAR(100),
                    descricao VARCHAR(500) NOT NULL,
                    unidade VARCHAR(20) NOT NULL,
                    tipo_composicao VARCHAR(20) DEFAULT 'separado',
                    preco_mao_obra FLOAT,
                    preco_material FLOAT,
                    preco_unitario FLOAT,
                    rateio_mo FLOAT DEFAULT 50,
                    rateio_mat FLOAT DEFAULT 50,
                    vezes_usado INTEGER DEFAULT 0,
                    ultima_utilizacao TIMESTAMP,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );
                CREATE INDEX idx_servico_usuario_user ON servico_usuario(user_id);
                CREATE INDEX idx_servico_usuario_descricao ON servico_usuario(descricao);
            """)
            logger.info("✅ Tabela servico_usuario criada!")
        else:
            logger.info("   ℹ️ Tabela servico_usuario já existe")

        # 4. Criar tabela orcamento_eng_etapa
        cur.execute("SELECT to_regclass('public.orcamento_eng_etapa');")
        if not cur.fetchone()[0]:
            cur.execute("""
                CREATE TABLE orcamento_eng_etapa (
                    id SERIAL PRIMARY KEY,
                    obra_id INTEGER NOT NULL REFERENCES obra(id) ON DELETE CASCADE,
                    codigo VARCHAR(20),
                    nome VARCHAR(200) NOT NULL,
                    ordem INTEGER DEFAULT 0,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );
                CREATE INDEX idx_orc_etapa_obra ON orcamento_eng_etapa(obra_id);
            """)
            logger.info("✅ Tabela orcamento_eng_etapa criada!")
        else:
            logger.info("   ℹ️ Tabela orcamento_eng_etapa já existe")

        # 5. Criar tabela orcamento_eng_item
        cur.execute("SELECT to_regclass('public.orcamento_eng_item');")
        if not cur.fetchone()[0]:
            cur.execute("""
                CREATE TABLE orcamento_eng_item (
                    id SERIAL PRIMARY KEY,
                    etapa_id INTEGER NOT NULL REFERENCES orcamento_eng_etapa(id) ON DELETE CASCADE,
                    codigo VARCHAR(20),
                    descricao VARCHAR(500) NOT NULL,
                    unidade VARCHAR(20) NOT NULL,
                    quantidade FLOAT DEFAULT 0,
                    tipo_composicao VARCHAR(20) DEFAULT 'separado',
                    preco_mao_obra FLOAT,
                    preco_material FLOAT,
                    preco_unitario FLOAT,
                    rateio_mo FLOAT DEFAULT 50,
                    rateio_mat FLOAT DEFAULT 50,
                    servico_id INTEGER,
                    valor_pago_mo FLOAT DEFAULT 0,
                    valor_pago_mat FLOAT DEFAULT 0,
                    ordem INTEGER DEFAULT 0,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );
                CREATE INDEX idx_orc_item_etapa ON orcamento_eng_item(etapa_id);
                CREATE INDEX idx_orc_item_servico ON orcamento_eng_item(servico_id);
            """)
            logger.info("✅ Tabela orcamento_eng_item criada!")
        else:
            logger.info("   ℹ️ Tabela orcamento_eng_item já existe")

        logger.info("✅ Módulo de Orçamento de Engenharia verificado!")

        # =================================================================
        # CAMPO CONCLUÍDO NO SERVIÇO
        # =================================================================
        logger.debug("🔄 Verificando campo concluido em servico...")
        cur.execute("SELECT column_name FROM information_schema.columns WHERE table_name = 'servico' AND column_name = 'concluido';")
        if not cur.fetchone():
            cur.execute("ALTER TABLE servico ADD COLUMN concluido BOOLEAN DEFAULT FALSE;")
            logger.info("✅ Coluna concluido adicionada em servico")

        cur.execute("SELECT column_name FROM information_schema.columns WHERE table_name = 'servico' AND column_name = 'data_conclusao';")
        if not cur.fetchone():
            cur.execute("ALTER TABLE servico ADD COLUMN data_conclusao DATE;")
            logger.info("✅ Coluna data_conclusao adicionada em servico")

        # =================================================================
        # MÓDULO AGENDA DE DEMANDAS - NOVA TABELA
        # =================================================================
        logger.debug("🔄 Verificando tabela agenda_demanda...")
        cur.execute("SELECT to_regclass('public.agenda_demanda');")
        if not cur.fetchone()[0]:
            logger.info("📝 Criando tabela agenda_demanda...")
            cur.execute("""
                CREATE TABLE agenda_demanda (
                    id SERIAL PRIMARY KEY,
                    obra_id INTEGER NOT NULL REFERENCES obra(id) ON DELETE CASCADE,

                    -- Dados básicos
                    descricao VARCHAR(255) NOT NULL,
                    tipo VARCHAR(50) NOT NULL DEFAULT 'material',
                    fornecedor VARCHAR(255),
                    telefone VARCHAR(50),

                    -- Valores
                    valor FLOAT,

                    -- Datas
                    data_prevista DATE NOT NULL,
                    data_conclusao DATE,

                    -- Status: aguardando, concluido, atrasado, cancelado
                    status VARCHAR(50) NOT NULL DEFAULT 'aguardando',

                    -- Origem: manual, pagamento, orcamento
                    origem VARCHAR(50) NOT NULL DEFAULT 'manual',

                    -- IDs de referência (para importações)
                    pagamento_servico_id INTEGER,
                    orcamento_item_id INTEGER,
                    servico_id INTEGER,

                    -- Observações
                    observacoes TEXT,

                    -- Timestamps
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );

                CREATE INDEX idx_agenda_demanda_obra ON agenda_demanda(obra_id);
                CREATE INDEX idx_agenda_demanda_data ON agenda_demanda(data_prevista);
                CREATE INDEX idx_agenda_demanda_status ON agenda_demanda(status);
            """)
            logger.info("✅ Tabela agenda_demanda criada!")
        else:
            logger.info("   ℹ️ Tabela agenda_demanda já existe")
            # Verificar e adicionar coluna horário se não existir
            cur.execute("""
                SELECT column_name FROM information_schema.columns
                WHERE table_name = 'agenda_demanda' AND column_name = 'horario'
            """)
            if not cur.fetchone():
                logger.info("   🔄 Adicionando coluna horário à tabela agenda_demanda...")
                cur.execute("ALTER TABLE agenda_demanda ADD COLUMN horario VARCHAR(10)")
                logger.info("   ✅ Coluna horário adicionada!")

        # =================================================================
        # MÓDULO DIÁRIO DE OBRAS - GARANTIR EXISTÊNCIA DAS TABELAS
        # =================================================================
        logger.debug("🔄 Verificando tabela diario_obra...")
        cur.execute("SELECT to_regclass('public.diario_obra');")
        if not cur.fetchone()[0]:
            logger.info("📝 Criando tabela diario_obra...")
            cur.execute("""
                CREATE TABLE diario_obra (
                    id SERIAL PRIMARY KEY,
                    obra_id INTEGER NOT NULL REFERENCES obra(id) ON DELETE CASCADE,
                    data DATE NOT NULL,
                    titulo VARCHAR(200) NOT NULL,
                    descricao TEXT,
                    clima VARCHAR(50),
                    temperatura VARCHAR(50),
                    equipe_presente TEXT,
                    atividades_realizadas TEXT,
                    responsavel VARCHAR(160),
                    planejamento_atividade_id INTEGER,
                    materiais_utilizados TEXT,
                    equipamentos_utilizados TEXT,
                    observacoes TEXT,
                    criado_por INTEGER,
                    criado_em TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    atualizado_em TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );
                CREATE INDEX idx_diario_obra_obra ON diario_obra(obra_id);
                CREATE INDEX idx_diario_obra_data ON diario_obra(data);
            """)
            logger.info("✅ Tabela diario_obra criada!")
        else:
            logger.info("   ℹ️ Tabela diario_obra já existe")
            # Garantir colunas que podem estar ausentes em bases antigas
            colunas_diario = [
                ('clima', 'VARCHAR(50)'),
                ('temperatura', 'VARCHAR(50)'),
                ('equipe_presente', 'TEXT'),
                ('atividades_realizadas', 'TEXT'),
                ('responsavel', 'VARCHAR(160)'),
                ('planejamento_atividade_id', 'INTEGER'),
                ('materiais_utilizados', 'TEXT'),
                ('equipamentos_utilizados', 'TEXT'),
                ('observacoes', 'TEXT'),
                ('criado_por', 'INTEGER'),
                ('criado_em', 'TIMESTAMP DEFAULT CURRENT_TIMESTAMP'),
                ('atualizado_em', 'TIMESTAMP DEFAULT CURRENT_TIMESTAMP'),
            ]
            for col, tipo in colunas_diario:
                cur.execute(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_name='diario_obra' AND column_name=%s;",
                    (col,)
                )
                if not cur.fetchone():
                    cur.execute(f"ALTER TABLE diario_obra ADD COLUMN {col} {tipo};")
                    logger.info(f"   ✅ Coluna {col} adicionada em diario_obra")

        logger.debug("🔄 Verificando tabela diario_imagens...")
        cur.execute("SELECT to_regclass('public.diario_imagens');")
        if not cur.fetchone()[0]:
            logger.info("📝 Criando tabela diario_imagens...")
            cur.execute("""
                CREATE TABLE diario_imagens (
                    id SERIAL PRIMARY KEY,
                    diario_id INTEGER NOT NULL REFERENCES diario_obra(id) ON DELETE CASCADE,
                    arquivo_nome VARCHAR(255) NOT NULL,
                    arquivo_base64 TEXT NOT NULL,
                    legenda VARCHAR(500),
                    ordem INTEGER DEFAULT 0,
                    criado_em TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );
                CREATE INDEX idx_diario_imagens_diario ON diario_imagens(diario_id);
            """)
            logger.info("✅ Tabela diario_imagens criada!")
        else:
            logger.info("   ℹ️ Tabela diario_imagens já existe")

        # Fase 5-D: Performance indexes (idempotent — IF NOT EXISTS)
        logger.debug("Adicionando indexes de performance Fase 5-D...")
        perf_indexes = [
            ("idx_perf_lancamento_obra_id",          "lancamento(obra_id)"),
            ("idx_perf_lancamento_data",              "lancamento(data)"),
            ("idx_perf_lancamento_status",            "lancamento(status)"),
            ("idx_perf_pagamento_futuro_obra_id",     "pagamento_futuro(obra_id)"),
            ("idx_perf_pagamento_futuro_status",      "pagamento_futuro(status)"),
            ("idx_perf_pagamento_servico_servico_id", "pagamento_servico(servico_id)"),
            ("idx_perf_parcela_individual_pag_id",   "parcela_individual(pagamento_parcelado_id)"),
            ("idx_perf_parcela_individual_status",   "parcela_individual(status)"),
            ("idx_perf_movimentacao_obra_id",         "movimentacao_caixa(obra_id)"),
        ]
        idx_ok = 0
        for idx_name, idx_def in perf_indexes:
            # Falha por-indice e isolada aqui via SAVEPOINT/ROLLBACK e nunca
            # propaga pro except de nivel de funcao (raise no fim de
            # run_auto_migration): um indice com coluna inexistente (ex.:
            # idx_perf_movimentacao_obra_id, coluna removida/renomeada) so
            # loga um warning e segue, NAO derruba o boot.
            try:
                cur.execute("SAVEPOINT before_idx")
                cur.execute(f"CREATE INDEX IF NOT EXISTS {idx_name} ON {idx_def};")
                cur.execute("RELEASE SAVEPOINT before_idx")
                idx_ok += 1
            except Exception as idx_err:
                cur.execute("ROLLBACK TO SAVEPOINT before_idx")
                cur.execute("RELEASE SAVEPOINT before_idx")
                logger.warning("   ⚠️ Index %s ignorado: %s", idx_name, idx_err)
        logger.info(f"Indexes Fase 5-D: {idx_ok}/{len(perf_indexes)} aplicados (IF NOT EXISTS)")

        # =================================================================
        # SUPERLINK — tabela de links de pagamento compartilháveis
        # itens JSONB: [{descricao, valor, contexto, forma, pix_chave, codigo_barras}]
        # =================================================================
        cur.execute("SELECT to_regclass('public.superlink');")
        if not cur.fetchone()[0]:
            logger.info("📝 Criando tabela superlink...")
            cur.execute("""
                CREATE TABLE superlink (
                    id          SERIAL PRIMARY KEY,
                    token       VARCHAR(64) NOT NULL UNIQUE,
                    grupo_id    INTEGER,
                    titulo      VARCHAR(255) NOT NULL,
                    itens       JSONB NOT NULL,
                    valor_total DOUBLE PRECISION NOT NULL DEFAULT 0,
                    criado_em   TIMESTAMP NOT NULL DEFAULT NOW(),
                    expira_em   TIMESTAMP NOT NULL
                );
                CREATE INDEX idx_superlink_token ON superlink (token);
            """)
            logger.info("✅ Tabela superlink criada!")
        else:
            logger.info("   ℹ️ Tabela superlink já existe")

        # Coluna refs: [{tabela, id}] para query ao vivo (aditiva, idempotente)
        cur.execute("ALTER TABLE superlink ADD COLUMN IF NOT EXISTS refs JSONB;")
        logger.info("auto_migration: refs garantida em superlink")

        # Vínculo orçamento em pagamento_servico (aditiva, idempotente).
        # As demais tabelas (lancamento, pagamento_futuro, boleto, pagamento_parcelado_v2)
        # já têm a coluna; só pagamento_servico faltava.
        cur.execute("ALTER TABLE pagamento_servico ADD COLUMN IF NOT EXISTS orcamento_item_id INTEGER;")
        logger.info("auto_migration: orcamento_item_id garantida em pagamento_servico")

        # RH: estado da obra (UF) — origem do piso da CCT. Aditivo, idempotente,
        # nullable (dado existente intacto).
        cur.execute("ALTER TABLE obra ADD COLUMN IF NOT EXISTS uf VARCHAR(2);")
        logger.info("auto_migration: coluna uf garantida em obra (RH)")

        # =================================================================
        # MÓDULO PESSOAL / RH — 6 tabelas (aditivo, idempotente)
        # Ordem de dependência: categoria_mo → convencao_coletiva →
        # convencao_valor → funcionario → pagamento_salario → encargo.
        # FKs para obra.id usam ON DELETE SET NULL (não apaga RH ao remover obra).
        # Nenhuma tabela existente é alterada.
        # =================================================================
        logger.info("📝 RH: garantindo tabelas do módulo Pessoal/RH...")

        cur.execute("""
            CREATE TABLE IF NOT EXISTS categoria_mo (
                id        SERIAL PRIMARY KEY,
                nome      VARCHAR(80) NOT NULL,
                descricao VARCHAR(200)
            );
            CREATE INDEX IF NOT EXISTS idx_categoria_mo_nome ON categoria_mo (nome);
        """)

        # Índice único (case-insensitive) em categoria_mo.nome — evita categorias
        # duplicadas criadas por confirmações de CCT concorrentes (RH-fix).
        # Guardado: só cria se não houver duplicatas hoje (não apaga/mescla
        # dado existente); se houver, apenas loga um aviso p/ limpeza manual.
        cur.execute("""
            SELECT lower(nome) FROM categoria_mo
            GROUP BY lower(nome) HAVING COUNT(*) > 1;
        """)
        dupes_categoria = cur.fetchall()
        if dupes_categoria:
            logger.warning(
                "⚠️ RH: categoria_mo tem nomes duplicados (case-insensitive) — "
                "pulando criação do índice único até limpeza manual: %s",
                [d[0] for d in dupes_categoria],
            )
        else:
            cur.execute("""
                CREATE UNIQUE INDEX IF NOT EXISTS idx_categoria_mo_nome_unique
                ON categoria_mo (lower(nome));
            """)

        cur.execute("""
            CREATE TABLE IF NOT EXISTS convencao_coletiva (
                id              SERIAL PRIMARY KEY,
                uf              VARCHAR(2) NOT NULL,
                sindicato       VARCHAR(160),
                vigencia_inicio DATE NOT NULL,
                vigencia_fim    DATE NOT NULL,
                arquivo_url     VARCHAR(500),
                status          VARCHAR(20) NOT NULL DEFAULT 'rascunho',
                data_upload     TIMESTAMP DEFAULT NOW()
            );
        """)

        cur.execute("""
            CREATE TABLE IF NOT EXISTS convencao_valor (
                id            SERIAL PRIMARY KEY,
                convencao_id  INTEGER NOT NULL REFERENCES convencao_coletiva(id) ON DELETE CASCADE,
                categoria_id  INTEGER NOT NULL REFERENCES categoria_mo(id),
                piso_salarial NUMERIC(12,2) NOT NULL,
                beneficios    JSONB DEFAULT '[]'::jsonb
            );
            CREATE INDEX IF NOT EXISTS idx_convencao_valor_convencao ON convencao_valor (convencao_id);
            CREATE INDEX IF NOT EXISTS idx_convencao_valor_categoria ON convencao_valor (categoria_id);
        """)

        cur.execute("""
            CREATE TABLE IF NOT EXISTS funcionario (
                id            SERIAL PRIMARY KEY,
                nome          VARCHAR(160) NOT NULL,
                cpf           VARCHAR(14),
                categoria_id  INTEGER NOT NULL REFERENCES categoria_mo(id),
                obra_id       INTEGER REFERENCES obra(id) ON DELETE SET NULL,
                salario       NUMERIC(12,2) NOT NULL,
                data_admissao DATE,
                data_demissao DATE,
                status        VARCHAR(20) NOT NULL DEFAULT 'ativo',
                data_criacao  TIMESTAMP DEFAULT NOW()
            );
            CREATE INDEX IF NOT EXISTS idx_funcionario_cpf ON funcionario (cpf);
            CREATE INDEX IF NOT EXISTS idx_funcionario_obra ON funcionario (obra_id);
            CREATE INDEX IF NOT EXISTS idx_funcionario_categoria ON funcionario (categoria_id);
        """)

        cur.execute("""
            CREATE TABLE IF NOT EXISTS pagamento_salario (
                id              SERIAL PRIMARY KEY,
                funcionario_id  INTEGER NOT NULL REFERENCES funcionario(id),
                competencia     VARCHAR(7) NOT NULL,
                tipo            VARCHAR(20) NOT NULL,
                valor           NUMERIC(12,2) NOT NULL,
                data_pagamento  DATE NOT NULL,
                obra_id         INTEGER REFERENCES obra(id) ON DELETE SET NULL,
                comprovante_url VARCHAR(500),
                observacao      VARCHAR(300),
                data_criacao    TIMESTAMP DEFAULT NOW()
            );
            CREATE INDEX IF NOT EXISTS idx_pag_salario_competencia ON pagamento_salario (competencia);
            CREATE INDEX IF NOT EXISTS idx_pag_salario_funcionario ON pagamento_salario (funcionario_id);
            CREATE INDEX IF NOT EXISTS idx_pag_salario_obra ON pagamento_salario (obra_id);
        """)

        cur.execute("""
            CREATE TABLE IF NOT EXISTS encargo (
                id             SERIAL PRIMARY KEY,
                tipo           VARCHAR(20) NOT NULL,
                competencia    VARCHAR(7) NOT NULL,
                vencimento     DATE,
                data_pagamento DATE,
                valor          NUMERIC(12,2) NOT NULL,
                arquivo_url    VARCHAR(500),
                obra_id        INTEGER REFERENCES obra(id) ON DELETE SET NULL,
                funcionario_id INTEGER REFERENCES funcionario(id) ON DELETE SET NULL,
                observacao     VARCHAR(300),
                data_criacao   TIMESTAMP DEFAULT NOW()
            );
            CREATE INDEX IF NOT EXISTS idx_encargo_competencia ON encargo (competencia);
            CREATE INDEX IF NOT EXISTS idx_encargo_tipo ON encargo (tipo);
            CREATE INDEX IF NOT EXISTS idx_encargo_obra ON encargo (obra_id);
        """)

        logger.info("✅ RH: 6 tabelas garantidas (categoria_mo, convencao_coletiva, "
                    "convencao_valor, funcionario, pagamento_salario, encargo)")

        # =================================================================
        # PONTO ELETRÔNICO (dentro de RH)
        # As batidas são preservadas em tabela própria; a folha é calculada a
        # partir delas e da jornada por funcionário. A referência externa
        # permite receber NSR do REP de forma idempotente.
        # =================================================================
        logger.info("📝 PONTO: garantindo jornada e marcações eletrônicas...")
        cur.execute("ALTER TABLE funcionario ADD COLUMN IF NOT EXISTS carga_horaria_diaria NUMERIC(5,2) NOT NULL DEFAULT 8;")
        cur.execute("ALTER TABLE funcionario ADD COLUMN IF NOT EXISTS horario_entrada TIME;")
        cur.execute("ALTER TABLE funcionario ADD COLUMN IF NOT EXISTS intervalo_minutos INTEGER NOT NULL DEFAULT 60;")
        cur.execute("ALTER TABLE funcionario ADD COLUMN IF NOT EXISTS dias_trabalho JSONB DEFAULT '[0,1,2,3,4]'::jsonb;")
        cur.execute("""
            CREATE TABLE IF NOT EXISTS ponto_marcacao (
                id                  SERIAL PRIMARY KEY,
                funcionario_id      INTEGER NOT NULL REFERENCES funcionario(id) ON DELETE CASCADE,
                data_hora           TIMESTAMP NOT NULL,
                tipo                VARCHAR(30) NOT NULL DEFAULT 'entrada',
                origem              VARCHAR(20) NOT NULL DEFAULT 'manual',
                referencia_externa  VARCHAR(120),
                observacao          VARCHAR(300),
                registrada_por_id   INTEGER REFERENCES "user"(id) ON DELETE SET NULL,
                data_criacao        TIMESTAMP DEFAULT NOW()
            );
            CREATE UNIQUE INDEX IF NOT EXISTS idx_ponto_marcacao_referencia
                ON ponto_marcacao (referencia_externa) WHERE referencia_externa IS NOT NULL;
            CREATE INDEX IF NOT EXISTS idx_ponto_marcacao_funcionario_data
                ON ponto_marcacao (funcionario_id, data_hora);
        """)
        logger.info("✅ PONTO: jornada e tabela ponto_marcacao garantidas")

        # =================================================================
        # MÓDULO FROTA — 7 tabelas (aditivo, idempotente)
        # Ordem de dependência: frota_condutor → frota_veiculo →
        # frota_movimentacao → frota_documento → frota_manutencao →
        # frota_abastecimento → frota_multa.
        # FKs para obra(id)/funcionario(id): ON DELETE SET NULL.
        # Sub-recursos → frota_veiculo(id): ON DELETE CASCADE.
        # imovel_id é referência FRACA ao banco admin (admin_imovel) — sem FK.
        # Nenhuma tabela existente é alterada.
        # =================================================================
        logger.info("📝 FROTA: garantindo tabelas do módulo Frota...")

        cur.execute("""
            CREATE TABLE IF NOT EXISTS frota_condutor (
                id             SERIAL PRIMARY KEY,
                nome           VARCHAR(160) NOT NULL,
                cpf            VARCHAR(14),
                telefone       VARCHAR(20),
                cnh_numero     VARCHAR(20),
                cnh_categoria  VARCHAR(5),
                cnh_validade   DATE,
                funcionario_id INTEGER REFERENCES funcionario(id) ON DELETE SET NULL,
                status         VARCHAR(20) NOT NULL DEFAULT 'ativo',
                observacao     VARCHAR(300),
                data_criacao   TIMESTAMP DEFAULT NOW()
            );
            CREATE INDEX IF NOT EXISTS idx_frota_condutor_cpf ON frota_condutor (cpf);
            CREATE INDEX IF NOT EXISTS idx_frota_condutor_funcionario ON frota_condutor (funcionario_id);
            CREATE INDEX IF NOT EXISTS idx_frota_condutor_cnh_validade ON frota_condutor (cnh_validade);
        """)

        cur.execute("""
            CREATE TABLE IF NOT EXISTS frota_veiculo (
                id                SERIAL PRIMARY KEY,
                placa             VARCHAR(10) NOT NULL,
                renavam           VARCHAR(20),
                chassi            VARCHAR(30),
                marca             VARCHAR(60),
                modelo            VARCHAR(80) NOT NULL,
                ano_fabricacao    INTEGER,
                ano_modelo        INTEGER,
                tipo              VARCHAR(30) NOT NULL DEFAULT 'carro',
                cor               VARCHAR(30),
                combustivel       VARCHAR(20),
                km_atual          INTEGER,
                status            VARCHAR(20) NOT NULL DEFAULT 'ativo',
                condutor_atual_id INTEGER REFERENCES frota_condutor(id) ON DELETE SET NULL,
                local_tipo        VARCHAR(10),
                obra_id           INTEGER REFERENCES obra(id) ON DELETE SET NULL,
                imovel_id         INTEGER,
                imovel_nome       VARCHAR(160),
                observacao        VARCHAR(300),
                data_criacao      TIMESTAMP DEFAULT NOW()
            );
            CREATE UNIQUE INDEX IF NOT EXISTS idx_frota_veiculo_placa ON frota_veiculo (upper(placa));
            CREATE INDEX IF NOT EXISTS idx_frota_veiculo_obra ON frota_veiculo (obra_id);
            CREATE INDEX IF NOT EXISTS idx_frota_veiculo_status ON frota_veiculo (status);
            -- Um condutor só pode estar no veículo atual de uma frota ativa.
            -- Não corrigimos registros antigos de forma arbitrária: se houver
            -- duplicidade legada, a aplicação continua disponível para a
            -- equipe revisá-la antes de o índice ser criado.
            DO $$
            BEGIN
                IF NOT EXISTS (
                    SELECT 1
                    FROM frota_veiculo
                    WHERE condutor_atual_id IS NOT NULL AND status <> 'inativo'
                    GROUP BY condutor_atual_id
                    HAVING COUNT(*) > 1
                ) THEN
                    EXECUTE 'CREATE UNIQUE INDEX IF NOT EXISTS uq_frota_veiculo_condutor_atual
                             ON frota_veiculo (condutor_atual_id)
                             WHERE condutor_atual_id IS NOT NULL AND status <> ''inativo''';
                ELSE
                    RAISE NOTICE 'Frota: há condutores com mais de um veículo ativo; índice único não criado.';
                END IF;
            END $$;
        """)

        cur.execute("""
            CREATE TABLE IF NOT EXISTS frota_movimentacao (
                id                SERIAL PRIMARY KEY,
                veiculo_id        INTEGER NOT NULL REFERENCES frota_veiculo(id) ON DELETE CASCADE,
                destino_tipo      VARCHAR(10) NOT NULL,
                obra_id           INTEGER REFERENCES obra(id) ON DELETE SET NULL,
                imovel_id         INTEGER,
                destino_nome      VARCHAR(160),
                data_movimentacao DATE NOT NULL,
                observacao        VARCHAR(300),
                data_criacao      TIMESTAMP DEFAULT NOW()
            );
            CREATE INDEX IF NOT EXISTS idx_frota_mov_veiculo ON frota_movimentacao (veiculo_id);
            CREATE INDEX IF NOT EXISTS idx_frota_mov_obra ON frota_movimentacao (obra_id);
        """)

        cur.execute("""
            CREATE TABLE IF NOT EXISTS frota_documento (
                id              SERIAL PRIMARY KEY,
                veiculo_id      INTEGER NOT NULL REFERENCES frota_veiculo(id) ON DELETE CASCADE,
                tipo            VARCHAR(20) NOT NULL,
                descricao       VARCHAR(160),
                data_vencimento DATE,
                valor           NUMERIC(12,2),
                arquivo_url     VARCHAR(500),
                observacao      VARCHAR(300),
                data_criacao    TIMESTAMP DEFAULT NOW()
            );
            CREATE INDEX IF NOT EXISTS idx_frota_doc_veiculo ON frota_documento (veiculo_id);
            CREATE INDEX IF NOT EXISTS idx_frota_doc_vencimento ON frota_documento (data_vencimento);
        """)

        cur.execute("""
            CREATE TABLE IF NOT EXISTS frota_manutencao (
                id           SERIAL PRIMARY KEY,
                veiculo_id   INTEGER NOT NULL REFERENCES frota_veiculo(id) ON DELETE CASCADE,
                tipo         VARCHAR(20) NOT NULL,
                descricao    VARCHAR(300),
                data         DATE NOT NULL,
                km           INTEGER,
                custo        NUMERIC(12,2) NOT NULL,
                oficina      VARCHAR(160),
                arquivo_url  VARCHAR(500),
                local_tipo   VARCHAR(10),
                obra_id      INTEGER REFERENCES obra(id) ON DELETE SET NULL,
                imovel_id    INTEGER,
                local_nome   VARCHAR(160),
                observacao   VARCHAR(300),
                data_criacao TIMESTAMP DEFAULT NOW()
            );
            CREATE INDEX IF NOT EXISTS idx_frota_manut_veiculo ON frota_manutencao (veiculo_id);
            CREATE INDEX IF NOT EXISTS idx_frota_manut_obra ON frota_manutencao (obra_id);
            CREATE INDEX IF NOT EXISTS idx_frota_manut_data ON frota_manutencao (data);
        """)

        # B-04: o PDF do boleto passa a viver no Storage; a coluna arquivo_pdf
        # (base64) fica para os registros antigos, que seguem sendo servidos
        # dela. Aditivo e idempotente.
        cur.execute("""
            ALTER TABLE boleto ADD COLUMN IF NOT EXISTS arquivo_path VARCHAR(500);
        """)

        cur.execute("""
            CREATE TABLE IF NOT EXISTS frota_posto_combustivel (
                id                SERIAL PRIMARY KEY,
                nome              VARCHAR(160) NOT NULL,
                nome_normalizado  VARCHAR(160) NOT NULL,
                unidade           VARCHAR(10) NOT NULL DEFAULT 'reais',
                ativo             BOOLEAN NOT NULL DEFAULT TRUE,
                data_criacao      TIMESTAMP NOT NULL DEFAULT NOW(),
                data_atualizacao  TIMESTAMP NOT NULL DEFAULT NOW()
            );
            -- Convenio pre-pago em dinheiro ('reais') ou em litros comprados
            -- adiantado ('litros'). Cadastros antigos ficam em 'reais'.
            ALTER TABLE frota_posto_combustivel
                ADD COLUMN IF NOT EXISTS unidade VARCHAR(10) NOT NULL DEFAULT 'reais';
            CREATE UNIQUE INDEX IF NOT EXISTS idx_frota_posto_nome_normalizado
                ON frota_posto_combustivel (nome_normalizado);
            CREATE INDEX IF NOT EXISTS idx_frota_posto_ativo_nome
                ON frota_posto_combustivel (ativo, nome);

            ALTER TABLE frota_posto_combustivel ENABLE ROW LEVEL SECURITY;
            DO $$
            BEGIN
                IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'anon') THEN
                    REVOKE ALL ON TABLE frota_posto_combustivel FROM anon;
                    REVOKE ALL ON SEQUENCE frota_posto_combustivel_id_seq FROM anon;
                END IF;
                IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'authenticated') THEN
                    REVOKE ALL ON TABLE frota_posto_combustivel FROM authenticated;
                    REVOKE ALL ON SEQUENCE frota_posto_combustivel_id_seq FROM authenticated;
                END IF;
                IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'service_role') THEN
                    REVOKE ALL ON TABLE frota_posto_combustivel FROM service_role;
                    REVOKE ALL ON SEQUENCE frota_posto_combustivel_id_seq FROM service_role;
                END IF;
            END $$;
        """)

        # Recargas: crédito pré-pago colocado na conta do posto. O saldo não é
        # armazenado — é sempre recargas menos abastecimentos daquele posto.
        cur.execute("""
            CREATE TABLE IF NOT EXISTS frota_posto_recarga (
                id             SERIAL PRIMARY KEY,
                posto_id       INTEGER NOT NULL REFERENCES frota_posto_combustivel(id) ON DELETE CASCADE,
                data           DATE NOT NULL,
                tipo           VARCHAR(10) NOT NULL DEFAULT 'recarga',
                valor          NUMERIC(12,2),
                litros         NUMERIC(10,2),
                observacao     VARCHAR(300),
                criado_por_id  INTEGER,
                data_criacao   TIMESTAMP NOT NULL DEFAULT NOW()
            );
            -- 'recarga' e credito comprado; 'ajuste' e a diferenca gravada
            -- quando o operador digita o saldo que o posto diz que ele tem.
            ALTER TABLE frota_posto_recarga
                ADD COLUMN IF NOT EXISTS tipo VARCHAR(10) NOT NULL DEFAULT 'recarga';
            -- Em posto de litros o saldo anda por litros; valor fica opcional
            -- (serve para registrar quanto se pagou, fora da conta do saldo).
            ALTER TABLE frota_posto_recarga
                ADD COLUMN IF NOT EXISTS litros NUMERIC(10,2);
            ALTER TABLE frota_posto_recarga ALTER COLUMN valor DROP NOT NULL;
            CREATE INDEX IF NOT EXISTS idx_frota_posto_recarga_posto
                ON frota_posto_recarga (posto_id);
            CREATE INDEX IF NOT EXISTS idx_frota_posto_recarga_data
                ON frota_posto_recarga (data);

            ALTER TABLE frota_posto_recarga ENABLE ROW LEVEL SECURITY;
            DO $$
            BEGIN
                IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'anon') THEN
                    REVOKE ALL ON TABLE frota_posto_recarga FROM anon;
                    REVOKE ALL ON SEQUENCE frota_posto_recarga_id_seq FROM anon;
                END IF;
                IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'authenticated') THEN
                    REVOKE ALL ON TABLE frota_posto_recarga FROM authenticated;
                    REVOKE ALL ON SEQUENCE frota_posto_recarga_id_seq FROM authenticated;
                END IF;
                IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'service_role') THEN
                    REVOKE ALL ON TABLE frota_posto_recarga FROM service_role;
                    REVOKE ALL ON SEQUENCE frota_posto_recarga_id_seq FROM service_role;
                END IF;
            END $$;
        """)

        # Aparelhos registrados para push nativo. O APK manda o token do FCM
        # em POST /notificacoes/dispositivos desde que o push foi escrito no
        # frontend; até agora não havia onde guardar.
        cur.execute("""
            CREATE TABLE IF NOT EXISTS dispositivo_push (
                id          SERIAL PRIMARY KEY,
                usuario_id  INTEGER NOT NULL REFERENCES "user"(id) ON DELETE CASCADE,
                token       VARCHAR(255) NOT NULL UNIQUE,
                plataforma  VARCHAR(20),
                criado_em   TIMESTAMP DEFAULT NOW(),
                visto_em    TIMESTAMP DEFAULT NOW()
            );
            CREATE INDEX IF NOT EXISTS idx_dispositivo_push_usuario
                ON dispositivo_push (usuario_id);

            ALTER TABLE dispositivo_push ENABLE ROW LEVEL SECURITY;
            DO $$
            BEGIN
                IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'anon') THEN
                    REVOKE ALL ON TABLE dispositivo_push FROM anon;
                    REVOKE ALL ON SEQUENCE dispositivo_push_id_seq FROM anon;
                END IF;
                IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'authenticated') THEN
                    REVOKE ALL ON TABLE dispositivo_push FROM authenticated;
                    REVOKE ALL ON SEQUENCE dispositivo_push_id_seq FROM authenticated;
                END IF;
                IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'service_role') THEN
                    REVOKE ALL ON TABLE dispositivo_push FROM service_role;
                    REVOKE ALL ON SEQUENCE dispositivo_push_id_seq FROM service_role;
                END IF;
            END $$;
        """)
        logger.info("auto_migration: tabela dispositivo_push garantida")

        cur.execute("""
            CREATE TABLE IF NOT EXISTS frota_abastecimento (
                id           SERIAL PRIMARY KEY,
                veiculo_id   INTEGER NOT NULL REFERENCES frota_veiculo(id) ON DELETE CASCADE,
                data         DATE NOT NULL,
                litros       NUMERIC(10,2),
                valor        NUMERIC(12,2) NOT NULL,
                km           INTEGER,
                combustivel  VARCHAR(20),
                posto        VARCHAR(160),
                posto_id     INTEGER REFERENCES frota_posto_combustivel(id) ON DELETE SET NULL,
                condutor_id  INTEGER REFERENCES frota_condutor(id) ON DELETE SET NULL,
                local_tipo   VARCHAR(10),
                obra_id      INTEGER REFERENCES obra(id) ON DELETE SET NULL,
                imovel_id    INTEGER,
                local_nome   VARCHAR(160),
                observacao   VARCHAR(300),
                data_criacao TIMESTAMP DEFAULT NOW()
            );
            CREATE INDEX IF NOT EXISTS idx_frota_abast_veiculo ON frota_abastecimento (veiculo_id);
            CREATE INDEX IF NOT EXISTS idx_frota_abast_obra ON frota_abastecimento (obra_id);
            CREATE INDEX IF NOT EXISTS idx_frota_abast_data ON frota_abastecimento (data);
        """)

        cur.execute("""
            CREATE TABLE IF NOT EXISTS frota_multa (
                id               SERIAL PRIMARY KEY,
                veiculo_id       INTEGER NOT NULL REFERENCES frota_veiculo(id) ON DELETE CASCADE,
                data_infracao    DATE NOT NULL,
                descricao        VARCHAR(300),
                valor            NUMERIC(12,2) NOT NULL,
                pontos           INTEGER,
                condutor_id      INTEGER REFERENCES frota_condutor(id) ON DELETE SET NULL,
                status_pagamento VARCHAR(20) NOT NULL DEFAULT 'pendente',
                data_pagamento   DATE,
                arquivo_url      VARCHAR(500),
                observacao       VARCHAR(300),
                data_criacao     TIMESTAMP DEFAULT NOW()
            );
            CREATE INDEX IF NOT EXISTS idx_frota_multa_veiculo ON frota_multa (veiculo_id);
            CREATE INDEX IF NOT EXISTS idx_frota_multa_status ON frota_multa (status_pagamento);
        """)

        # Integração e-Frotas: campos aditivos preservam todas as multas que
        # já foram cadastradas manualmente. O evento bruto é guardado para
        # auditoria e para diagnosticar mudanças futuras no payload do SERPRO.
        cur.execute("""
            ALTER TABLE frota_multa ADD COLUMN IF NOT EXISTS origem VARCHAR(30) NOT NULL DEFAULT 'manual';
            ALTER TABLE frota_multa ADD COLUMN IF NOT EXISTS codigo_orgao_autuador VARCHAR(30);
            ALTER TABLE frota_multa ADD COLUMN IF NOT EXISTS numero_auto_infracao VARCHAR(80);
            ALTER TABLE frota_multa ADD COLUMN IF NOT EXISTS codigo_infracao VARCHAR(30);
            ALTER TABLE frota_multa ADD COLUMN IF NOT EXISTS gravidade VARCHAR(30);
            ALTER TABLE frota_multa ADD COLUMN IF NOT EXISTS local_autuacao VARCHAR(300);
            ALTER TABLE frota_multa ADD COLUMN IF NOT EXISTS municipio_autuacao VARCHAR(120);
            ALTER TABLE frota_multa ADD COLUMN IF NOT EXISTS uf_autuacao VARCHAR(2);
            ALTER TABLE frota_multa ADD COLUMN IF NOT EXISTS data_notificacao_autuacao DATE;
            ALTER TABLE frota_multa ADD COLUMN IF NOT EXISTS data_notificacao_penalidade DATE;
            ALTER TABLE frota_multa ADD COLUMN IF NOT EXISTS data_limite_defesa DATE;
            ALTER TABLE frota_multa ADD COLUMN IF NOT EXISTS data_vencimento_penalidade DATE;
            ALTER TABLE frota_multa ADD COLUMN IF NOT EXISTS situacao_efrotas VARCHAR(20);
            ALTER TABLE frota_multa ADD COLUMN IF NOT EXISTS fase_efrotas VARCHAR(20);
            ALTER TABLE frota_multa ADD COLUMN IF NOT EXISTS motivo_situacao_efrotas VARCHAR(300);
            ALTER TABLE frota_multa ADD COLUMN IF NOT EXISTS atualizado_efrotas_em TIMESTAMP;
            CREATE INDEX IF NOT EXISTS idx_frota_multa_origem ON frota_multa (origem);
            CREATE UNIQUE INDEX IF NOT EXISTS uq_frota_multa_efrotas_auto
                ON frota_multa (veiculo_id, codigo_orgao_autuador, numero_auto_infracao, codigo_infracao)
                WHERE codigo_orgao_autuador IS NOT NULL
                  AND numero_auto_infracao IS NOT NULL
                  AND codigo_infracao IS NOT NULL;

            ALTER TABLE frota_condutor
                ADD COLUMN IF NOT EXISTS usuario_id INTEGER REFERENCES "user"(id) ON DELETE SET NULL;
            CREATE INDEX IF NOT EXISTS idx_frota_condutor_usuario ON frota_condutor (usuario_id);

            CREATE TABLE IF NOT EXISTS frota_efrotas_evento (
                id               SERIAL PRIMARY KEY,
                id_rastreamento  VARCHAR(100) UNIQUE,
                tipo_evento      VARCHAR(50),
                status           VARCHAR(20) NOT NULL DEFAULT 'recebido',
                erro             VARCHAR(500),
                payload          JSONB NOT NULL,
                multa_id         INTEGER REFERENCES frota_multa(id) ON DELETE SET NULL,
                recebido_em      TIMESTAMP NOT NULL DEFAULT NOW(),
                processado_em    TIMESTAMP
            );
            CREATE INDEX IF NOT EXISTS idx_frota_efrotas_evento_multa
                ON frota_efrotas_evento (multa_id);

            CREATE TABLE IF NOT EXISTS frota_efrotas_sincronizacao (
                id                   SERIAL PRIMARY KEY,
                solicitado_por_id    INTEGER REFERENCES "user"(id) ON DELETE SET NULL,
                data_inicio          DATE NOT NULL,
                data_fim             DATE NOT NULL,
                placas               JSONB,
                status               VARCHAR(20) NOT NULL DEFAULT 'em_andamento',
                eventos_recebidos    INTEGER NOT NULL DEFAULT 0,
                importadas           INTEGER NOT NULL DEFAULT 0,
                atualizadas          INTEGER NOT NULL DEFAULT 0,
                duplicadas           INTEGER NOT NULL DEFAULT 0,
                ignoradas            INTEGER NOT NULL DEFAULT 0,
                erros                INTEGER NOT NULL DEFAULT 0,
                mensagem             VARCHAR(500),
                iniciado_em          TIMESTAMP NOT NULL DEFAULT NOW(),
                finalizado_em        TIMESTAMP
            );
            CREATE INDEX IF NOT EXISTS idx_frota_efrotas_sync_inicio
                ON frota_efrotas_sincronizacao (iniciado_em DESC);
            ALTER TABLE frota_efrotas_sincronizacao
                ADD COLUMN IF NOT EXISTS atualizadas INTEGER NOT NULL DEFAULT 0;
        """)

        # Abastecimento via link do motorista — colunas aditivas no registro de
        # abastecimento + a tabela de autorização. `solicitacao_id` e
        # `criado_por_id` são referências FRACAS (sem FK), no mesmo padrão do
        # módulo Solicitações.
        cur.execute("ALTER TABLE frota_abastecimento ADD COLUMN IF NOT EXISTS preco_litro NUMERIC(10,3);")
        cur.execute("ALTER TABLE frota_abastecimento ADD COLUMN IF NOT EXISTS comprovante_url VARCHAR(500);")
        cur.execute("ALTER TABLE frota_abastecimento ADD COLUMN IF NOT EXISTS origem VARCHAR(20);")
        cur.execute("ALTER TABLE frota_abastecimento ADD COLUMN IF NOT EXISTS solicitacao_id INTEGER;")

        cur.execute("""
            CREATE TABLE IF NOT EXISTS frota_abastecimento_solicitacao (
                id                   SERIAL PRIMARY KEY,
                veiculo_id           INTEGER NOT NULL REFERENCES frota_veiculo(id) ON DELETE CASCADE,
                condutor_id          INTEGER REFERENCES frota_condutor(id) ON DELETE SET NULL,
                token                VARCHAR(64) NOT NULL,
                status               VARCHAR(20) NOT NULL DEFAULT 'pendente',
                combustivel          VARCHAR(20),
                limite_valor         NUMERIC(12,2),
                observacao           VARCHAR(300),
                criado_por_id        INTEGER,
                criado_em            TIMESTAMP DEFAULT NOW(),
                expira_em            TIMESTAMP NOT NULL,
                km                   INTEGER,
                litros               NUMERIC(10,2),
                preco_litro          NUMERIC(10,3),
                valor_total          NUMERIC(12,2),
                posto                VARCHAR(160),
                posto_id             INTEGER REFERENCES frota_posto_combustivel(id) ON DELETE SET NULL,
                data_abastecimento   DATE,
                comprovante_url      VARCHAR(500),
                observacao_motorista VARCHAR(300),
                enviado_em           TIMESTAMP,
                ocr_status           VARCHAR(20),
                ocr_dados            JSONB,
                ocr_tentativas       INTEGER NOT NULL DEFAULT 0,
                abastecimento_id     INTEGER
            );
            CREATE UNIQUE INDEX IF NOT EXISTS idx_frota_abast_sol_token
                ON frota_abastecimento_solicitacao (token);
            CREATE INDEX IF NOT EXISTS idx_frota_abast_sol_veiculo
                ON frota_abastecimento_solicitacao (veiculo_id);
            CREATE INDEX IF NOT EXISTS idx_frota_abast_sol_status
                ON frota_abastecimento_solicitacao (status);
        """)

        # Cadastro reutilizável de postos. O texto continua no abastecimento
        # como snapshot histórico; posto_id liga os lançamentos novos e migra
        # nomes já existentes sem apagar nem reescrever esse snapshot.
        cur.execute("""
            ALTER TABLE frota_abastecimento
                ADD COLUMN IF NOT EXISTS posto_id INTEGER
                REFERENCES frota_posto_combustivel(id) ON DELETE SET NULL;
            ALTER TABLE frota_abastecimento_solicitacao
                ADD COLUMN IF NOT EXISTS posto_id INTEGER
                REFERENCES frota_posto_combustivel(id) ON DELETE SET NULL;
            CREATE INDEX IF NOT EXISTS idx_frota_abast_posto
                ON frota_abastecimento (posto_id);
            CREATE INDEX IF NOT EXISTS idx_frota_abast_sol_posto
                ON frota_abastecimento_solicitacao (posto_id);

            INSERT INTO frota_posto_combustivel (nome, nome_normalizado)
            SELECT MIN(nome), nome_normalizado
            FROM (
                SELECT REGEXP_REPLACE(BTRIM(posto), E'\\\\s+', ' ', 'g') AS nome,
                       LOWER(REGEXP_REPLACE(BTRIM(posto), E'\\\\s+', ' ', 'g')) AS nome_normalizado
                FROM frota_abastecimento
                WHERE BTRIM(COALESCE(posto, '')) <> ''
                UNION ALL
                SELECT REGEXP_REPLACE(BTRIM(posto), E'\\\\s+', ' ', 'g') AS nome,
                       LOWER(REGEXP_REPLACE(BTRIM(posto), E'\\\\s+', ' ', 'g')) AS nome_normalizado
                FROM frota_abastecimento_solicitacao
                WHERE BTRIM(COALESCE(posto, '')) <> ''
            ) nomes
            GROUP BY nome_normalizado
            ON CONFLICT (nome_normalizado) DO NOTHING;

            UPDATE frota_abastecimento abastecimento
            SET posto_id = posto.id
            FROM frota_posto_combustivel posto
            WHERE abastecimento.posto_id IS NULL
              AND BTRIM(COALESCE(abastecimento.posto, '')) <> ''
              AND posto.nome_normalizado = LOWER(
                  REGEXP_REPLACE(BTRIM(abastecimento.posto), E'\\\\s+', ' ', 'g')
              );

            UPDATE frota_abastecimento_solicitacao solicitacao
            SET posto_id = posto.id
            FROM frota_posto_combustivel posto
            WHERE solicitacao.posto_id IS NULL
              AND BTRIM(COALESCE(solicitacao.posto, '')) <> ''
              AND posto.nome_normalizado = LOWER(
                  REGEXP_REPLACE(BTRIM(solicitacao.posto), E'\\\\s+', ' ', 'g')
              );
        """)

        logger.info("✅ FROTA: 11 tabelas garantidas (frota_condutor, frota_veiculo, "
                    "frota_movimentacao, frota_documento, frota_manutencao, "
                    "frota_posto_combustivel, frota_abastecimento, frota_multa, "
                    "frota_abastecimento_solicitacao, frota_efrotas_evento, "
                    "frota_efrotas_sincronizacao)")

        # =================================================================
        # MÓDULO SOLICITAÇÕES (compras) — 4 tabelas (aditivo, idempotente)
        # Ordem: solicitacao_compra → solicitacao_item / solicitacao_cotacao
        # → solicitacao_config (singleton id=1, criada sob demanda pela API).
        # obra_id: ON DELETE CASCADE (Obra não tem relationship ORM p/ cá —
        # o CASCADE no banco evita quebrar a exclusão de obra).
        # cotacao_aprovada_id / pagamento_futuro_id / aprovador_id são
        # referências FRACAS (sem FK) — nenhuma tabela existente é alterada.
        # =================================================================
        logger.info("📝 SOLICITAÇÕES: garantindo tabelas do módulo Solicitações...")

        cur.execute("""
            CREATE TABLE IF NOT EXISTS solicitacao_compra (
                id                  SERIAL PRIMARY KEY,
                obra_id             INTEGER NOT NULL REFERENCES obra(id) ON DELETE CASCADE,
                solicitante_id      INTEGER REFERENCES "user"(id) ON DELETE SET NULL,
                data_criacao        TIMESTAMP DEFAULT NOW(),
                data_necessidade    DATE,
                tipo                VARCHAR(30) NOT NULL DEFAULT 'Material',
                status              VARCHAR(30) NOT NULL DEFAULT 'Aberta',
                observacao          TEXT,
                token_publico       VARCHAR(64) NOT NULL,
                cotacao_aprovada_id INTEGER,
                pagamento_futuro_id INTEGER,
                aprovador_id        INTEGER,
                data_decisao        TIMESTAMP,
                motivo_rejeicao     VARCHAR(300),
                rejeitado_por_id    INTEGER,
                data_rejeicao       TIMESTAMP,
                justificativa_rejeicao VARCHAR(1000),
                justificada_por_id  INTEGER,
                data_justificativa  TIMESTAMP,
                atendida_por_id     INTEGER,
                data_atendimento    TIMESTAMP,
                observacao_atendimento VARCHAR(300),
                arquivo_url         VARCHAR(500)
            );
            CREATE UNIQUE INDEX IF NOT EXISTS idx_solicitacao_token ON solicitacao_compra (token_publico);
            CREATE INDEX IF NOT EXISTS idx_solicitacao_obra ON solicitacao_compra (obra_id);
            CREATE INDEX IF NOT EXISTS idx_solicitacao_status ON solicitacao_compra (status);
        """)

        cur.execute("""
            CREATE TABLE IF NOT EXISTS solicitacao_item (
                id             SERIAL PRIMARY KEY,
                solicitacao_id INTEGER NOT NULL REFERENCES solicitacao_compra(id) ON DELETE CASCADE,
                descricao      VARCHAR(300) NOT NULL,
                quantidade     NUMERIC(12,2) NOT NULL,
                unidade        VARCHAR(20),
                observacao     VARCHAR(300)
            );
            CREATE INDEX IF NOT EXISTS idx_solicitacao_item_sol ON solicitacao_item (solicitacao_id);
        """)

        cur.execute("""
            CREATE TABLE IF NOT EXISTS solicitacao_cotacao (
                id                 SERIAL PRIMARY KEY,
                solicitacao_id     INTEGER NOT NULL REFERENCES solicitacao_compra(id) ON DELETE CASCADE,
                fornecedor         VARCHAR(150) NOT NULL,
                valor_total        NUMERIC(12,2) NOT NULL,
                condicao_pagamento VARCHAR(200),
                prazo_entrega      VARCHAR(100),
                observacao         VARCHAR(300),
                arquivo_url        VARCHAR(500),
                arquivos           JSONB,
                criado_por_id      INTEGER REFERENCES "user"(id) ON DELETE SET NULL,
                data_criacao       TIMESTAMP DEFAULT NOW()
            );
            CREATE INDEX IF NOT EXISTS idx_solicitacao_cot_sol ON solicitacao_cotacao (solicitacao_id);
        """)

        cur.execute("""
            CREATE TABLE IF NOT EXISTS solicitacao_config (
                id             INTEGER PRIMARY KEY,
                alertados_ids  JSONB,
                aprovadores_ids JSONB,
                limite_valor   DOUBLE PRECISION,
                atualizado_em  TIMESTAMP
            );
        """)

        # Baixa do comprador (status 'Atendida') — colunas aditivas em bases
        # que já tinham o módulo. atendida_por_id é referência FRACA (sem FK).
        cur.execute("ALTER TABLE solicitacao_compra ADD COLUMN IF NOT EXISTS atendida_por_id INTEGER;")
        cur.execute("ALTER TABLE solicitacao_compra ADD COLUMN IF NOT EXISTS data_atendimento TIMESTAMP;")
        cur.execute("ALTER TABLE solicitacao_compra ADD COLUMN IF NOT EXISTS observacao_atendimento VARCHAR(300);")

        # Recusa com justificativa do solicitante e novo envio para aprovação.
        # Colunas aditivas mantêm a compatibilidade das bases já existentes.
        cur.execute("ALTER TABLE solicitacao_compra ADD COLUMN IF NOT EXISTS rejeitado_por_id INTEGER;")
        cur.execute("ALTER TABLE solicitacao_compra ADD COLUMN IF NOT EXISTS data_rejeicao TIMESTAMP;")
        cur.execute("ALTER TABLE solicitacao_compra ADD COLUMN IF NOT EXISTS justificativa_rejeicao VARCHAR(1000);")
        cur.execute("ALTER TABLE solicitacao_compra ADD COLUMN IF NOT EXISTS justificada_por_id INTEGER;")
        cur.execute("ALTER TABLE solicitacao_compra ADD COLUMN IF NOT EXISTS data_justificativa TIMESTAMP;")

        # Anexo da própria solicitação (lista de materiais/projeto) — aditivo.
        cur.execute("ALTER TABLE solicitacao_compra ADD COLUMN IF NOT EXISTS arquivo_url VARCHAR(500);")
        # Vários arquivos podem compor uma única proposta do fornecedor.
        # `arquivo_url` permanece como legado; `arquivos` guarda a lista nova.
        cur.execute("ALTER TABLE solicitacao_cotacao ADD COLUMN IF NOT EXISTS arquivos JSONB;")

        # Comentários com menção @usuario (conversa solicitante ↔ comprador).
        # autor_id SET NULL preserva a conversa se o usuário for removido.
        cur.execute("""
            CREATE TABLE IF NOT EXISTS solicitacao_comentario (
                id              SERIAL PRIMARY KEY,
                solicitacao_id  INTEGER NOT NULL REFERENCES solicitacao_compra(id) ON DELETE CASCADE,
                autor_id        INTEGER REFERENCES "user"(id) ON DELETE SET NULL,
                texto           VARCHAR(1000) NOT NULL,
                mencionados_ids JSONB,
                data_criacao    TIMESTAMP DEFAULT NOW()
            );
            CREATE INDEX IF NOT EXISTS idx_solicitacao_coment_sol ON solicitacao_comentario (solicitacao_id);
        """)

        # Superlink de entrega (motorista, sem login) — um por solicitação;
        # regenerar troca o token e invalida o link anterior.
        cur.execute("""
            CREATE TABLE IF NOT EXISTS solicitacao_entrega (
                id                 SERIAL PRIMARY KEY,
                solicitacao_id     INTEGER NOT NULL UNIQUE REFERENCES solicitacao_compra(id) ON DELETE CASCADE,
                token              VARCHAR(64) NOT NULL UNIQUE,
                criado_por_id      INTEGER REFERENCES "user"(id) ON DELETE SET NULL,
                criado_em          TIMESTAMP DEFAULT NOW(),
                entregue_em        TIMESTAMP,
                observacao_entrega VARCHAR(500)
            );
        """)

        # Comentário do superlink de entrega: autor_id NULL + nome público.
        cur.execute("ALTER TABLE solicitacao_comentario ADD COLUMN IF NOT EXISTS autor_nome_publico VARCHAR(60);")

        logger.info("✅ SOLICITAÇÕES: 6 tabelas garantidas (solicitacao_compra, "
                    "solicitacao_item, solicitacao_cotacao, solicitacao_config, "
                    "solicitacao_comentario, solicitacao_entrega) "
                    "+ colunas de atendimento, anexo e autor público")

        # =================================================================
        # MÓDULO ALMOXARIFADO (externo) — catálogo e histórico de estoque.
        # Não há coluna de saldo: cada saldo é derivado das movimentações, o
        # que mantém entradas, entregas de EPI/fardamento e ajustes auditáveis.
        # =================================================================
        logger.info("📝 ALMOXARIFADO: garantindo catálogo e movimentações...")
        cur.execute("""
            CREATE TABLE IF NOT EXISTS almoxarifado_item (
                id              SERIAL PRIMARY KEY,
                codigo          VARCHAR(60),
                nome            VARCHAR(160) NOT NULL,
                categoria       VARCHAR(30) NOT NULL DEFAULT 'outro',
                unidade         VARCHAR(20) NOT NULL DEFAULT 'un',
                tamanho         VARCHAR(30),
                estoque_minimo  NUMERIC(12,2) NOT NULL DEFAULT 0,
                modalidade      VARCHAR(20) NOT NULL DEFAULT 'proprio',
                valor_unitario  NUMERIC(12,2) NOT NULL DEFAULT 0,
                valor_locacao_mensal NUMERIC(12,2) NOT NULL DEFAULT 0,
                descricao       TEXT,
                ativo           BOOLEAN NOT NULL DEFAULT TRUE,
                data_criacao    TIMESTAMP DEFAULT NOW()
            );
            CREATE UNIQUE INDEX IF NOT EXISTS idx_almoxarifado_item_codigo
                ON almoxarifado_item (codigo) WHERE codigo IS NOT NULL;
            CREATE INDEX IF NOT EXISTS idx_almoxarifado_item_nome ON almoxarifado_item (nome);
            CREATE INDEX IF NOT EXISTS idx_almoxarifado_item_ativo ON almoxarifado_item (ativo);
        """)
        cur.execute("ALTER TABLE almoxarifado_item ADD COLUMN IF NOT EXISTS modalidade VARCHAR(20) NOT NULL DEFAULT 'proprio';")
        cur.execute("ALTER TABLE almoxarifado_item ADD COLUMN IF NOT EXISTS valor_unitario NUMERIC(12,2) NOT NULL DEFAULT 0;")
        cur.execute("ALTER TABLE almoxarifado_item ADD COLUMN IF NOT EXISTS valor_locacao_mensal NUMERIC(12,2) NOT NULL DEFAULT 0;")
        cur.execute("""
            CREATE TABLE IF NOT EXISTS almoxarifado_movimentacao (
                id                  SERIAL PRIMARY KEY,
                item_id             INTEGER NOT NULL REFERENCES almoxarifado_item(id) ON DELETE CASCADE,
                tipo                VARCHAR(20) NOT NULL,
                quantidade          NUMERIC(12,2) NOT NULL,
                data_movimentacao   DATE NOT NULL,
                funcionario_id      INTEGER REFERENCES funcionario(id) ON DELETE SET NULL,
                obra_id             INTEGER REFERENCES obra(id) ON DELETE SET NULL,
                usuario_id          INTEGER REFERENCES "user"(id) ON DELETE SET NULL,
                fornecedor          VARCHAR(160),
                dias_locacao        INTEGER,
                data_vencimento     DATE,
                valor_financeiro    NUMERIC(12,2),
                orcamento_item_id   INTEGER,
                observacao          VARCHAR(300),
                data_criacao        TIMESTAMP DEFAULT NOW()
            );
            CREATE INDEX IF NOT EXISTS idx_almoxarifado_mov_item_data
                ON almoxarifado_movimentacao (item_id, data_movimentacao);
            CREATE INDEX IF NOT EXISTS idx_almoxarifado_mov_funcionario
                ON almoxarifado_movimentacao (funcionario_id);
            CREATE INDEX IF NOT EXISTS idx_almoxarifado_mov_obra
                ON almoxarifado_movimentacao (obra_id);
            CREATE INDEX IF NOT EXISTS idx_almoxarifado_mov_tipo
                ON almoxarifado_movimentacao (tipo);
        """)
        cur.execute("ALTER TABLE almoxarifado_movimentacao ADD COLUMN IF NOT EXISTS fornecedor VARCHAR(160);")
        cur.execute("ALTER TABLE almoxarifado_movimentacao ADD COLUMN IF NOT EXISTS dias_locacao INTEGER;")
        cur.execute("ALTER TABLE almoxarifado_movimentacao ADD COLUMN IF NOT EXISTS data_vencimento DATE;")
        cur.execute("ALTER TABLE almoxarifado_movimentacao ADD COLUMN IF NOT EXISTS valor_financeiro NUMERIC(12,2);")
        cur.execute("ALTER TABLE almoxarifado_movimentacao ADD COLUMN IF NOT EXISTS orcamento_item_id INTEGER;")
        cur.execute("ALTER TABLE pagamento_futuro ADD COLUMN IF NOT EXISTS almoxarifado_movimentacao_id INTEGER;")
        cur.execute("ALTER TABLE lancamento ADD COLUMN IF NOT EXISTS almoxarifado_movimentacao_id INTEGER;")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_pagamento_futuro_almox_mov ON pagamento_futuro (almoxarifado_movimentacao_id);")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_lancamento_almox_mov ON lancamento (almoxarifado_movimentacao_id);")
        logger.info("✅ ALMOXARIFADO: tabelas almoxarifado_item e movimentacao garantidas")

        # =================================================================
        # MÓDULO PLANEJAMENTO OPERACIONAL
        # Tabelas ficam inacessíveis pelo Data API do Supabase. O acesso é
        # exclusivamente pelo backend Flask, que aplica JWT + escopo de obra.
        # =================================================================
        cur.execute("""
            CREATE TABLE IF NOT EXISTS planejamento_atividade (
                id SERIAL PRIMARY KEY,
                obra_id INTEGER NOT NULL REFERENCES obra(id) ON DELETE CASCADE,
                orcamento_item_id INTEGER REFERENCES orcamento_eng_item(id) ON DELETE SET NULL,
                cronograma_id INTEGER REFERENCES cronograma_obra(id) ON DELETE SET NULL,
                titulo VARCHAR(240) NOT NULL,
                descricao TEXT,
                etapa_nome VARCHAR(200),
                origem VARCHAR(20) NOT NULL DEFAULT 'manual',
                status VARCHAR(20) NOT NULL DEFAULT 'a_planejar',
                prioridade VARCHAR(20) NOT NULL DEFAULT 'normal',
                responsavel VARCHAR(160),
                equipe VARCHAR(160),
                data_inicio DATE,
                data_fim DATE,
                quantidade_planejada NUMERIC(14,3) NOT NULL DEFAULT 0,
                quantidade_executada NUMERIC(14,3) NOT NULL DEFAULT 0,
                unidade VARCHAR(24) NOT NULL DEFAULT 'un',
                observacoes TEXT,
                criado_por_user_id INTEGER REFERENCES "user"(id) ON DELETE SET NULL,
                versao INTEGER NOT NULL DEFAULT 1,
                created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
                CONSTRAINT ck_planejamento_atividade_status
                    CHECK (status IN ('a_planejar','pronto','em_andamento','impedido','concluido')),
                CONSTRAINT ck_planejamento_atividade_origem
                    CHECK (origem IN ('manual','orcamento','planilha')),
                CONSTRAINT ck_planejamento_atividade_prioridade
                    CHECK (prioridade IN ('baixa','normal','alta','critica')),
                CONSTRAINT ck_planejamento_atividade_quantidades
                    CHECK (quantidade_planejada >= 0 AND quantidade_executada >= 0),
                CONSTRAINT ck_planejamento_atividade_datas
                    CHECK (data_fim IS NULL OR data_inicio IS NULL OR data_fim >= data_inicio)
            );
            CREATE UNIQUE INDEX IF NOT EXISTS uq_planejamento_atividade_orcamento_item
                ON planejamento_atividade (obra_id, orcamento_item_id)
                WHERE orcamento_item_id IS NOT NULL;
            CREATE INDEX IF NOT EXISTS idx_planejamento_atividade_obra_status
                ON planejamento_atividade (obra_id, status);
            CREATE INDEX IF NOT EXISTS idx_planejamento_atividade_obra_periodo
                ON planejamento_atividade (obra_id, data_inicio, data_fim);
            CREATE INDEX IF NOT EXISTS idx_planejamento_atividade_cronograma
                ON planejamento_atividade (cronograma_id)
                WHERE cronograma_id IS NOT NULL;

            CREATE TABLE IF NOT EXISTS planejamento_apontamento (
                id SERIAL PRIMARY KEY,
                atividade_id INTEGER NOT NULL REFERENCES planejamento_atividade(id) ON DELETE CASCADE,
                quantidade NUMERIC(14,3) NOT NULL,
                tipo_apontamento VARCHAR(20) NOT NULL DEFAULT 'quantidade',
                percentual NUMERIC(5,2),
                data_apontamento DATE NOT NULL,
                observacao TEXT,
                registrado_por_user_id INTEGER REFERENCES "user"(id) ON DELETE SET NULL,
                created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
                CONSTRAINT ck_planejamento_apontamento_quantidade CHECK (quantidade > 0),
                CONSTRAINT ck_planejamento_apontamento_tipo
                    CHECK (tipo_apontamento IN ('quantidade','percentual')),
                CONSTRAINT ck_planejamento_apontamento_percentual
                    CHECK (percentual IS NULL OR (percentual > 0 AND percentual <= 100))
            );
            ALTER TABLE planejamento_apontamento
                ADD COLUMN IF NOT EXISTS tipo_apontamento VARCHAR(20) NOT NULL DEFAULT 'quantidade';
            ALTER TABLE planejamento_apontamento
                ADD COLUMN IF NOT EXISTS percentual NUMERIC(5,2);
            CREATE INDEX IF NOT EXISTS idx_planejamento_apontamento_atividade_data
                ON planejamento_apontamento (atividade_id, data_apontamento);

            CREATE TABLE IF NOT EXISTS planejamento_restricao (
                id SERIAL PRIMARY KEY,
                atividade_id INTEGER NOT NULL REFERENCES planejamento_atividade(id) ON DELETE CASCADE,
                tipo VARCHAR(24) NOT NULL,
                descricao VARCHAR(500) NOT NULL,
                status VARCHAR(20) NOT NULL DEFAULT 'aberta',
                responsavel VARCHAR(160),
                data_limite DATE,
                observacoes TEXT,
                resolvida_em TIMESTAMPTZ,
                criada_por_user_id INTEGER REFERENCES "user"(id) ON DELETE SET NULL,
                created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
                CONSTRAINT ck_planejamento_restricao_tipo
                    CHECK (tipo IN ('material','projeto','equipe','equipamento','predecessora','outro')),
                CONSTRAINT ck_planejamento_restricao_status
                    CHECK (status IN ('aberta','resolvida','cancelada'))
            );
            CREATE INDEX IF NOT EXISTS idx_planejamento_restricao_atividade_status
                ON planejamento_restricao (atividade_id, status);
            CREATE INDEX IF NOT EXISTS idx_planejamento_restricao_aberta_limite
                ON planejamento_restricao (data_limite)
                WHERE status = 'aberta';

            CREATE TABLE IF NOT EXISTS planejamento_fechamento (
                id SERIAL PRIMARY KEY,
                obra_id INTEGER NOT NULL REFERENCES obra(id) ON DELETE CASCADE,
                semana_inicio DATE NOT NULL,
                semana_fim DATE NOT NULL,
                planejadas INTEGER NOT NULL DEFAULT 0,
                concluidas INTEGER NOT NULL DEFAULT 0,
                ppc NUMERIC(5,2) NOT NULL DEFAULT 0,
                motivos_nao_conclusao JSONB,
                aprendizado TEXT,
                fechado_por_user_id INTEGER REFERENCES "user"(id) ON DELETE SET NULL,
                created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
                CONSTRAINT uq_planejamento_fechamento_obra_semana
                    UNIQUE (obra_id, semana_inicio),
                CONSTRAINT ck_planejamento_fechamento_metricas
                    CHECK (planejadas >= 0 AND concluidas >= 0 AND ppc >= 0 AND ppc <= 100)
            );
            CREATE INDEX IF NOT EXISTS idx_planejamento_fechamento_obra_semana
                ON planejamento_fechamento (obra_id, semana_inicio);
        """)
        for table_name in (
            'planejamento_atividade',
            'planejamento_apontamento',
            'planejamento_restricao',
            'planejamento_fechamento',
        ):
            cur.execute(f'ALTER TABLE {table_name} ENABLE ROW LEVEL SECURITY;')
            cur.execute(
                f'REVOKE ALL ON TABLE {table_name} FROM anon, authenticated, service_role;'
            )
        for sequence_name in (
            'planejamento_atividade_id_seq',
            'planejamento_apontamento_id_seq',
            'planejamento_restricao_id_seq',
            'planejamento_fechamento_id_seq',
        ):
            cur.execute(
                f'REVOKE ALL ON SEQUENCE {sequence_name} FROM anon, authenticated, service_role;'
            )
        logger.info("✅ PLANEJAMENTO: schema, índices e bloqueio do Data API garantidos")

        # Previsão de desembolso, isolada dos lançamentos e pagamentos.
        cur.execute("""
            CREATE TABLE IF NOT EXISTS cronograma_financeiro_servico (
                servico_id INTEGER PRIMARY KEY REFERENCES servico(id) ON DELETE CASCADE,
                semana_inicio DATE NOT NULL,
                valor_semanal_centavos BIGINT NOT NULL,
                CONSTRAINT ck_cronograma_financeiro_valor CHECK (valor_semanal_centavos > 0)
            );
            ALTER TABLE cronograma_financeiro_servico ENABLE ROW LEVEL SECURITY;
            REVOKE ALL ON TABLE cronograma_financeiro_servico
                FROM PUBLIC, anon, authenticated, service_role;

            CREATE TABLE IF NOT EXISTS cronograma_financeiro_grupo (
                id SERIAL PRIMARY KEY,
                obra_id INTEGER NOT NULL REFERENCES obra(id) ON DELETE CASCADE,
                nome VARCHAR(100) NOT NULL,
                semana_inicio DATE,
                valor_semanal_centavos BIGINT,
                CONSTRAINT ck_cronograma_financeiro_grupo_previsao CHECK (
                    (semana_inicio IS NULL AND valor_semanal_centavos IS NULL) OR
                    (semana_inicio IS NOT NULL AND valor_semanal_centavos IS NOT NULL AND valor_semanal_centavos > 0)
                )
            );
            CREATE INDEX IF NOT EXISTS ix_cronograma_financeiro_grupo_obra_id
                ON cronograma_financeiro_grupo (obra_id);

            CREATE TABLE IF NOT EXISTS cronograma_financeiro_grupo_item (
                servico_id INTEGER PRIMARY KEY REFERENCES servico(id) ON DELETE CASCADE,
                grupo_id INTEGER NOT NULL REFERENCES cronograma_financeiro_grupo(id) ON DELETE CASCADE
            );
            CREATE INDEX IF NOT EXISTS ix_cronograma_financeiro_grupo_item_grupo_id
                ON cronograma_financeiro_grupo_item (grupo_id);
            ALTER TABLE cronograma_financeiro_grupo ENABLE ROW LEVEL SECURITY;
            ALTER TABLE cronograma_financeiro_grupo_item ENABLE ROW LEVEL SECURITY;
            REVOKE ALL ON TABLE cronograma_financeiro_grupo, cronograma_financeiro_grupo_item
                FROM PUBLIC, anon, authenticated, service_role;
            REVOKE ALL ON SEQUENCE cronograma_financeiro_grupo_id_seq
                FROM PUBLIC, anon, authenticated, service_role;

            CREATE TABLE IF NOT EXISTS cronograma_financeiro_titulo (
                tipo VARCHAR(24) NOT NULL,
                titulo_id INTEGER NOT NULL,
                obra_id INTEGER NOT NULL REFERENCES obra(id) ON DELETE CASCADE,
                data_prevista DATE,
                PRIMARY KEY (tipo, titulo_id)
            );
            CREATE INDEX IF NOT EXISTS ix_cronograma_financeiro_titulo_obra_id
                ON cronograma_financeiro_titulo (obra_id);
            ALTER TABLE cronograma_financeiro_titulo ENABLE ROW LEVEL SECURITY;
            REVOKE ALL ON TABLE cronograma_financeiro_titulo
                FROM PUBLIC, anon, authenticated, service_role;

            DO $cronograma_manual$
            BEGIN
                IF to_regclass('public.cronograma_financeiro_desembolso') IS NULL THEN
                    CREATE TABLE cronograma_financeiro_desembolso (
                        id SERIAL PRIMARY KEY,
                        servico_id INTEGER REFERENCES servico(id) ON DELETE CASCADE,
                        grupo_id INTEGER REFERENCES cronograma_financeiro_grupo(id) ON DELETE CASCADE,
                        data DATE NOT NULL,
                        valor_centavos BIGINT NOT NULL,
                        CONSTRAINT ck_cronograma_desembolso_item CHECK ((servico_id IS NULL) <> (grupo_id IS NULL)),
                        CONSTRAINT ck_cronograma_desembolso_valor CHECK (valor_centavos > 0),
                        CONSTRAINT uq_cronograma_desembolso_servico_data UNIQUE (servico_id, data),
                        CONSTRAINT uq_cronograma_desembolso_grupo_data UNIQUE (grupo_id, data)
                    );
                    INSERT INTO cronograma_financeiro_desembolso (servico_id, data, valor_centavos)
                    SELECT servico_id, semana_inicio, valor_semanal_centavos FROM cronograma_financeiro_servico;
                    INSERT INTO cronograma_financeiro_desembolso (grupo_id, data, valor_centavos)
                    SELECT id, semana_inicio, valor_semanal_centavos FROM cronograma_financeiro_grupo
                    WHERE semana_inicio IS NOT NULL;
                END IF;
            END
            $cronograma_manual$;
            ALTER TABLE cronograma_financeiro_desembolso ENABLE ROW LEVEL SECURITY;
            REVOKE ALL ON TABLE cronograma_financeiro_desembolso
                FROM PUBLIC, anon, authenticated, service_role;
            REVOKE ALL ON SEQUENCE cronograma_financeiro_desembolso_id_seq
                FROM PUBLIC, anon, authenticated, service_role;
        """)

        # =================================================================
        # TELEGRAM (aditivo, idempotente) — vínculo usuário ↔ chat do bot.
        # Toda notificação do sino também sai pelo bot quando o usuário
        # vinculou o Telegram (best-effort; exige TELEGRAM_BOT_TOKEN no app).
        # Tabela própria — a tabela "user" não é alterada.
        # =================================================================
        logger.info("📝 TELEGRAM: garantindo tabela de vínculos...")
        cur.execute("""
            CREATE TABLE IF NOT EXISTS telegram_vinculo (
                id            SERIAL PRIMARY KEY,
                user_id       INTEGER NOT NULL UNIQUE REFERENCES "user"(id) ON DELETE CASCADE,
                chat_id       VARCHAR(32),
                chat_nome     VARCHAR(120),
                link_code     VARCHAR(32),
                criado_em     TIMESTAMP DEFAULT NOW(),
                atualizado_em TIMESTAMP
            );
        """)
        # Preferências por categoria (NULL = todas; [] = nenhuma) — aditivo.
        cur.execute("ALTER TABLE telegram_vinculo ADD COLUMN IF NOT EXISTS tipos JSONB;")
        logger.info("✅ TELEGRAM: tabela telegram_vinculo garantida (+ coluna tipos)")

        # =================================================================
        # ACESSOS POR MÓDULO (aditivo, idempotente)
        # NULL = todos os módulos (comportamento anterior preservado).
        # Invariante: o usuário id=1 (Diego, ex-admin_principal) é o ÚNICO
        # master do sistema — qualquer outro master é rebaixado a administrador
        # em todo boot. Amarrado ao id (não ao username) p/ sobreviver a renomes.
        # =================================================================
        # Boletos parcelados: código de barras por parcela (aditivo, idempotente).
        cur.execute("ALTER TABLE parcela_individual ADD COLUMN IF NOT EXISTS codigo_barras VARCHAR(60);")
        logger.info("auto_migration: codigo_barras garantida em parcela_individual")

        cur.execute('ALTER TABLE "user" ADD COLUMN IF NOT EXISTS modulos_permitidos JSONB;')
        cur.execute("""
            UPDATE "user" SET role='administrador'
            WHERE role='master' AND id <> 1;
        """)
        if cur.rowcount:
            logger.warning("⚠️ ACESSOS: %s usuário(s) master rebaixado(s) a administrador "
                           "(único master é o usuário id=1)", cur.rowcount)
        logger.info("✅ ACESSOS: coluna modulos_permitidos garantida em user")

        conn.commit()
        cur.close()
        conn.close()
        logger.info("🎉 AUTO-MIGRATION CONCLUÍDA!")

    except Exception as e:
        # Nem toda falha conhecida chega aqui: o loop de indices de perf
        # (SAVEPOINT/ROLLBACK por indice, acima) e o dedup de categoria_mo
        # em _resolver_categoria (routes/rh.py) ja isolam seus proprios
        # erros esperados localmente. Este raise cobre falhas genuinamente
        # inesperadas (schema quebrado, conexao caiu no meio, etc.) e
        # propositalmente derruba o boot em vez de mascarar o problema.
        logger.exception(f"❌ Erro na auto-migration: {e}")
        traceback.print_exc()
        raise
    finally:
        # Fechar a conexão devolve o advisory lock. Importa no caminho de
        # erro: sem isto o outro worker esperaria os 240s inteiros por um
        # lock que já não tem dono útil.
        if conn is not None:
            try:
                conn.close()
            except Exception:
                logger.debug("auto_migration: conexão já estava fechada")
