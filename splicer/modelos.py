"""Tabelas do banco de dados. Mudou uma coluna aqui? Veja também banco.py."""
import json
import re
from flask_login import UserMixin
from datetime import datetime, date
from sqlalchemy.orm import deferred
from werkzeug.security import generate_password_hash, check_password_hash
from .base import db


# --------- Models ---------
# v207 — senhas criptografadas. PBKDF2 (~103 caracteres) cabe na coluna password VARCHAR(120).
_PW_METHOD = "pbkdf2:sha256:600000"

def _pw_is_hash(value) -> bool:
    return bool(re.match(r"^pbkdf2:sha256:\d+\$[^$]+\$[0-9a-f]{64}$", value or ""))


class User(UserMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(80), unique=True, nullable=False)
    password = db.Column(db.String(120), nullable=False)  # v207: sempre criptografada (set_password)
    is_admin = db.Column(db.Boolean, default=False)
    is_master_owner = db.Column(db.Boolean, default=False, nullable=False)  # dono master: vê preços reais
    splicer_name = db.Column(db.String(120), nullable=True)  # nome que aparece como Splicer nos lançamentos
    is_company_owner = db.Column(db.Boolean, default=False, nullable=False)  # dono de empresa: vê registros da própria empresa
    company_name = db.Column(db.String(120), nullable=True)  # nome da empresa a que o usuário pertence
    # Permissões granulares
    is_active = db.Column(db.Boolean, default=True, nullable=False)  # se False, login bloqueado
    can_access_expenses = db.Column(db.Boolean, default=False, nullable=False)  # pode acessar módulo de despesas
    can_view_values = db.Column(db.Boolean, default=True, nullable=False)  # pode ver valores financeiros nos lançamentos
    # Montador: só lança caixas montadas e vê o próprio histórico (v122)
    is_montador = db.Column(db.Boolean, default=False, nullable=True)
    is_construcao = db.Column(db.Boolean, default=False, nullable=True)  # v162 — equipe de construção (marca cabo passado)
    last_login = db.Column(db.DateTime, nullable=True)  # v173 — último acesso
    # v133: splicer com acesso de VISUALIZAÇÃO à Montagem (modo montagem no mapa + rota por proximidade)
    can_montagem = db.Column(db.Boolean, default=False, nullable=True)

    # Mapas interativos aos quais o usuário (splicer) tem acesso explícito.
    maps_with_access = db.relationship(
        "CompanyMap",
        secondary="map_splicer_access",
        back_populates="allowed_splicers",
        lazy="select",
    )

    def set_password(self, raw: str) -> None:
        self.password = generate_password_hash(raw, method=_PW_METHOD)

    def check_password(self, raw: str) -> bool:
        return _pw_is_hash(self.password) and check_password_hash(self.password, raw or "")


class CompanyConfig(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(120), unique=True, nullable=False)
    included_splices = db.Column(db.Integer, default=1, nullable=False)  # fusões inclusas por lançamento
    invoice_address = db.Column(db.Text, nullable=True)  # nome + endereço p/ usar na invoice


class Project(db.Model):
    """Projeto dentro de uma empresa, com regras e valores próprios."""
    id = db.Column(db.Integer, primary_key=True)
    company = db.Column(db.String(120), nullable=False, index=True)
    name = db.Column(db.String(200), nullable=False)
    # Se None, usa o valor da empresa (CompanyConfig.included_splices)
    included_splices = db.Column(db.Integer, nullable=True)
    # Prazo de pagamento em dias após a criação do payroll
    payment_days = db.Column(db.Integer, nullable=True, default=30)
    # Valor pago ao montador por caixa montada neste projeto (v122). None = projeto sem montagem.
    montador_box_price_usd = db.Column(db.Float, nullable=True)

    __table_args__ = (
        db.UniqueConstraint('company', 'name', name='uq_project_company_name'),
    )


class SystemConfig(db.Model):
    """Configurações gerais do sistema (dados da sua empresa para sair na invoice)."""
    id = db.Column(db.Integer, primary_key=True)
    my_company_name = db.Column(db.String(200), nullable=True)
    my_company_address = db.Column(db.Text, nullable=True)
    my_company_tax_id = db.Column(db.String(120), nullable=True)
    my_company_email = db.Column(db.String(120), nullable=True)
    my_company_phone = db.Column(db.String(60), nullable=True)
    geoapify_api_key = db.Column(db.String(255), nullable=True)
    board_header = db.Column(db.String(120), nullable=True)


class Invoice(db.Model):
    """Invoices geradas para controle contábil."""
    id = db.Column(db.Integer, primary_key=True)
    number = db.Column(db.String(50), nullable=False, unique=True)
    company = db.Column(db.String(120), nullable=False)
    start_date = db.Column(db.Date, nullable=True)
    end_date = db.Column(db.Date, nullable=True)
    total_usd = db.Column(db.Float, nullable=False, default=0.0)
    status = db.Column(db.String(20), nullable=False, default="pending")  # pending / paid
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    created_by = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True)
    pdf_filename = db.Column(db.String(255), nullable=True)
    pdf_content_type = db.Column(db.String(100), nullable=True)
    pdf_data = db.Column(db.LargeBinary, nullable=True)

    created_by_user = db.relationship('User', foreign_keys=[created_by], backref=db.backref('invoices_created', lazy=True))

class DeviceType(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(120), nullable=False)
    value_usd = db.Column(db.Float, default=0.0, nullable=False)
    owner_value_usd = db.Column(db.Float, nullable=True)  # preço real do owner
    owner_value_meio_usd = db.Column(db.Float, nullable=True)
    owner_value_ponta_usd = db.Column(db.Float, nullable=True)
    # Valores específicos para MEIO/PONTA (quando mid_end_enabled no mapa).
    # Se NULL, cai no value_usd padrão.
    value_meio_usd = db.Column(db.Float, nullable=True)
    value_ponta_usd = db.Column(db.Float, nullable=True)
    # Ribbon: quando True, o lancamento usa fitas (ribbon_count) em vez de fusoes.
    is_ribbon = db.Column(db.Boolean, default=False, nullable=False)
    ribbon_price_usd = db.Column(db.Float, nullable=True)  # valor fixo por fita
    # Codigos de cobranca do dispositivo
    # billing_code       = codigo padrao (quando nao ha MEIO/PONTA ou sem distincao)
    # billing_code_meio  = codigo especifico quando lancamento for MEIO
    # billing_code_ponta = codigo especifico quando lancamento for PONTA
    billing_code       = db.Column(db.String(30), nullable=True)
    billing_code_meio  = db.Column(db.String(30), nullable=True)
    billing_code_ponta = db.Column(db.String(30), nullable=True)
    company = db.Column(db.String(120), nullable=True)  # se None = valor padrao
    project_id = db.Column(db.Integer, db.ForeignKey('project.id'), nullable=True, index=True)
    project = db.relationship('Project', backref=db.backref('device_types', lazy=True))

class SpliceTier(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    min_splices = db.Column(db.Integer, nullable=False)
    max_splices = db.Column(db.Integer, nullable=True)
    price_per_splice_usd = db.Column(db.Float, default=0.0, nullable=False)
    owner_price_per_splice_usd = db.Column(db.Float, nullable=True)  # preço real do owner
    # Codigo de cobranca (opcional): codigo unico por faixa de fusoes (ex: FS01)
    code_splice = db.Column(db.String(30), nullable=True)
    company = db.Column(db.String(120), nullable=True)
    project_id = db.Column(db.Integer, db.ForeignKey('project.id'), nullable=True, index=True)
    project = db.relationship('Project', backref=db.backref('splice_tiers', lazy=True))


class HourlyRate(db.Model):
    """Valor por hora configurado por projeto/empresa para lancamentos de horas."""
    id = db.Column(db.Integer, primary_key=True)
    rate_usd = db.Column(db.Float, default=0.0, nullable=False)
    billing_code = db.Column(db.String(30), nullable=True)
    description = db.Column(db.String(120), nullable=True)  # ex: "Reparo / Conserto"
    company = db.Column(db.String(120), nullable=True)
    project_id = db.Column(db.Integer, db.ForeignKey('project.id'), nullable=True, index=True)
    project = db.relationship('Project', backref=db.backref('hourly_rates', lazy=True))


class HourRecord(db.Model):
    """Lancamento de horas trabalhadas (conserto, reparo, etc.)."""
    id = db.Column(db.Integer, primary_key=True)
    company = db.Column(db.String(120), nullable=True)
    project_id = db.Column(db.Integer, db.ForeignKey('project.id'), nullable=True, index=True)
    project = db.relationship('Project', backref=db.backref('hour_records', lazy=True))
    splicer = db.Column(db.String(120), nullable=True)
    created_date = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    hours = db.Column(db.Float, nullable=False, default=0.0)
    description = db.Column(db.String(255), nullable=True)
    rate_usd = db.Column(db.Float, default=0.0)
    total_usd = db.Column(db.Float, default=0.0)
    billing_code = db.Column(db.String(30), nullable=True)
    map_name = db.Column(db.String(200), nullable=True)


class ServiceCode(db.Model):
    """Cadastro de códigos de serviço (SHH01, SHS02, OHE15, etc.)."""
    __tablename__ = "service_code"
    id            = db.Column(db.Integer, primary_key=True)
    code          = db.Column(db.String(30), nullable=False)        # ex: SHH01
    description   = db.Column(db.String(255), nullable=False)       # ex: Splicer per hour
    unit_price    = db.Column(db.Float, default=0.0, nullable=False) # preço ADM
    owner_price   = db.Column(db.Float, nullable=True)              # preço owner (só master vê)
    by_quantity   = db.Column(db.Boolean, default=True, nullable=False) # True=qty×price, False=fixo
    company       = db.Column(db.String(120), nullable=True)
    project_id    = db.Column(db.Integer, db.ForeignKey("project.id"), nullable=True, index=True)
    project       = db.relationship("Project", backref=db.backref("service_codes", lazy=True))


class ServiceEntry(db.Model):
    """Lançamento de um código de serviço (por dia)."""
    __tablename__ = "service_entry"
    id            = db.Column(db.Integer, primary_key=True)
    company       = db.Column(db.String(120), nullable=True)
    project_id    = db.Column(db.Integer, db.ForeignKey("project.id"), nullable=True, index=True)
    project       = db.relationship("Project", backref=db.backref("service_entries", lazy=True))
    map_name      = db.Column(db.String(200), nullable=True)
    splicer       = db.Column(db.String(120), nullable=True)
    entry_date    = db.Column(db.DateTime, nullable=True)           # data do serviço
    created_at    = db.Column(db.DateTime, default=datetime.utcnow)
    service_code_id = db.Column(db.Integer, db.ForeignKey("service_code.id"), nullable=True)
    service_code  = db.relationship("ServiceCode")
    code          = db.Column(db.String(30), nullable=True)         # cópia do código
    description   = db.Column(db.String(255), nullable=True)        # cópia da descrição
    quantity      = db.Column(db.Float, default=1.0, nullable=False)
    unit_price    = db.Column(db.Float, default=0.0, nullable=False)
    total_usd     = db.Column(db.Float, default=0.0, nullable=False)
    notes         = db.Column(db.String(255), nullable=True)        # observação opcional

# Associação entre mapas interativos e splicers que podem acessá-los.
map_splicer_access = db.Table(
    "map_splicer_access",
    db.Column("map_id", db.Integer, db.ForeignKey("company_map.id"), primary_key=True),
    db.Column("user_id", db.Integer, db.ForeignKey("user.id"), primary_key=True),
)
class CompanyMap(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    company = db.Column(db.String(120), nullable=False, index=True)
    name = db.Column(db.String(200), nullable=False)
    project_id = db.Column(db.Integer, db.ForeignKey('project.id'), nullable=True, index=True)
    project = db.relationship('Project', backref=db.backref('maps', lazy=True))

    # Opcional (por mapa): habilita seleção MEIO/PONTA no lançamento.
    # Só aparece no Entry se mid_end_enabled=1.
    mid_end_enabled = db.Column(db.Boolean, nullable=False, default=False)
    included_splices_meio = db.Column(db.Integer, nullable=True)   # inclusas quando MEIO
    included_splices_ponta = db.Column(db.Integer, nullable=True)  # inclusas quando PONTA

    # Cores personalizadas por seção (JSON: { "SEC A": "#ff0000", ... })
    section_colors_json = db.Column(db.Text, nullable=True)

    # Permite criação automática de dispositivos via foto (Foto Auto)
    photo_create_enabled = db.Column(db.Boolean, nullable=False, default=False)
    # Mapa ativo = aparece na lista principal; inativo = colapsado
    is_active = db.Column(db.Boolean, nullable=False, default=True)

    # Splicers com permissão explícita para acessar esse mapa no módulo interativo.
    allowed_splicers = db.relationship(
        "User",
        secondary=map_splicer_access,
        back_populates="maps_with_access",
        lazy="select",
    )


class Record(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    map = db.Column(db.String(200))
    type = db.Column(db.String(120))
    splices = db.Column(db.Integer)
    device = db.Column(db.String(120))
    splicer = db.Column(db.String(120))
    created_date = db.Column(db.DateTime, nullable=True)
    company = db.Column(db.String(120), nullable=True)
    project_id = db.Column(db.Integer, db.ForeignKey('project.id'), nullable=True, index=True)
    project = db.relationship('Project', backref=db.backref('records', lazy=True))

    # Coordenadas (opcional): para mapa interativo
    latitude = db.Column(db.Float, nullable=True)
    longitude = db.Column(db.Float, nullable=True)

    # Informações adicionais do dispositivo (fibra usada, porta, etc.)
    device_info = db.Column(db.String(255), nullable=True)
    ft_in = db.Column(db.String(120), nullable=True)
    ft_out = db.Column(db.String(120), nullable=True)
    can_cable_count = db.Column(db.Integer, nullable=True)
    can_cables_json = db.Column(db.Text, nullable=True)

    # Snapshot (opcional): se o mapa estiver configurado com MEIO/PONTA,
    # salvamos o tipo escolhido e quantas fusões inclusas foram aplicadas.
    map_role = db.Column(db.String(10), nullable=True)  # 'MEIO' / 'PONTA'
    included_splices_applied = db.Column(db.Integer, nullable=True)

    # Seção lógica do mapa (grupo alimentado por um splitter/ramal específico)
    section = db.Column(db.String(120), nullable=True)
    geo_address = db.Column(db.String(255), nullable=True)
    pon_name = db.Column(db.String(120), nullable=True)
    splitter_name = db.Column(db.String(120), nullable=True)
    source_from = db.Column(db.String(120), nullable=True)
    source_out = db.Column(db.String(120), nullable=True)
    ote_label = db.Column(db.String(120), nullable=True)
    port_label = db.Column(db.String(120), nullable=True)

    # Subida (placed): marcado quando o dispositivo físico foi instalado no campo
    is_placed = db.Column(db.Boolean, default=False)
    placed_by = db.Column(db.String(120), nullable=True)   # nome de quem subiu
    placed_at = db.Column(db.DateTime, nullable=True)       # quando foi subido

    price_splices_usd = db.Column(db.Float, default=0.0)
    price_device_usd = db.Column(db.Float, default=0.0)
    total_usd = db.Column(db.Float, default=0.0)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    # Ribbon: quando o dispositivo e do tipo ribbon, armazena a qtd de fitas
    ribbon_count = db.Column(db.Integer, nullable=True)
    # Ativo/Inativo: False = dispositivo desativado (pin vermelho no mapa)
    # NULL ou True = ativo (comportamento padrao)
    is_active = db.Column(db.Boolean, nullable=True, default=None)
    # Codigos de cobranca calculados automaticamente no lancamento
    # Armazenados como JSON: ["FS01", "FS15"] etc.
    billing_codes_json = db.Column(db.Text, nullable=True)

    # Testes (níveis por fusão, armazenados como CSV) e flag de concluído
    test_levels = db.Column(db.Text, nullable=True)
    test_done = db.Column(db.Boolean, default=False)
    test_date = db.Column(db.DateTime, nullable=True)
    # v144 — teste extra em 1577 nm (fica separado do teste 1310; nunca apaga o 1310)
    test1577_levels = db.Column(db.Text, nullable=True)
    test1577_date = db.Column(db.DateTime, nullable=True)

    # v123 — Modelo da caixa e montagem (caixa deixada pronta com o splitter pelo montador)
    box_model = db.Column(db.String(120), nullable=True)
    mont_done_at = db.Column(db.DateTime, nullable=True)     # quando o montador deixou pronta
    mont_done_by = db.Column(db.String(120), nullable=True)  # nome do montador
    mont_list_id = db.Column(db.Integer, nullable=True)      # lista de montagem em que foi confirmada
    # v138 — caixa já feita por outra empresa (nós não vamos fazer) → pin amarelo
    other_company = db.Column(db.Boolean, nullable=True, default=None)
    # v139 — montador avisa que falta splitter na caixa pedida
    missing_splitter = db.Column(db.String(200), nullable=True)
    missing_at = db.Column(db.DateTime, nullable=True)
    missing_by = db.Column(db.String(120), nullable=True)


class RecordPhoto(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    record_id = db.Column(db.Integer, db.ForeignKey('record.id'), nullable=False)
    filename = db.Column(db.String(255), nullable=False)
    content_type = db.Column(db.String(100))
    data = deferred(db.Column(db.LargeBinary, nullable=False))  # may be empty bytes when stored in R2
    r2_key = db.Column(db.String(512))
    r2_thumb_key = db.Column(db.String(512))
    size_bytes = db.Column(db.Integer)
    thumb_data = deferred(db.Column(db.LargeBinary))
    thumb_content_type = db.Column(db.String(100))
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    is_test = db.Column(db.Boolean, default=False)

    record = db.relationship('Record', backref=db.backref('photos', lazy=True))


class PhotoHash(db.Model):
    """v147 — assinatura (MD5) de cada foto salva, para ignorar foto repetida no Foto Auto.
    Tabela separada de propósito: não altera a tabela record_photo."""
    __tablename__ = "photo_hash"
    photo_id = db.Column(db.Integer, primary_key=True, autoincrement=False)
    raw_md5 = db.Column(db.String(32), index=True)   # arquivo como foi enviado
    opt_md5 = db.Column(db.String(32), index=True)   # arquivo como ficou salvo (otimizado)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)


class CamLink(db.Model):
    """v160 — link de câmera por usuário (celular tira foto com carimbo e manda para o dispositivo).
    Tabela nova e separada: não altera user/record."""
    __tablename__ = "cam_link"
    user_id = db.Column(db.Integer, primary_key=True, autoincrement=False)
    token = db.Column(db.String(64), unique=True, index=True, nullable=False)
    record_id = db.Column(db.Integer, nullable=True)   # dispositivo escolhido no iPad/computador
    set_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)


class ConsAccess(db.Model):
    """v163 — o que o usuário da Construção pode ver: uma empresa inteira (map_id vazio) ou mapas escolhidos."""
    __tablename__ = "cons_access"
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, index=True, nullable=False)
    company = db.Column(db.String(120), nullable=True)
    map_id = db.Column(db.Integer, nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)


class CableSegment(db.Model):
    """v162 — trecho de cabo no mapa (rua entre duas caixas). status: pending (vermelho) / done (verde).
    Tabela nova: não altera record/user."""
    __tablename__ = "cable_segment"
    id = db.Column(db.Integer, primary_key=True)
    map_id = db.Column(db.Integer, index=True, nullable=False)
    a_record_id = db.Column(db.Integer, nullable=True)
    b_record_id = db.Column(db.Integer, nullable=True)
    cable_name = db.Column(db.String(120), nullable=True)
    coords = db.Column(db.Text, nullable=False)        # JSON [[lat,lng],...]
    length_m = db.Column(db.Float, nullable=True)
    status = db.Column(db.String(20), default="pending", nullable=False)
    updated_by = db.Column(db.String(120), nullable=True)
    updated_at = db.Column(db.DateTime, nullable=True)
    created_by = db.Column(db.String(120), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)


class AuditLog(db.Model):
    """v173 — histórico de acesso e ações (só admin vê). Tabela nova, não altera nada existente."""
    __tablename__ = "audit_log"
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, index=True, nullable=True)
    username = db.Column(db.String(120), nullable=True)
    action = db.Column(db.String(60), index=True, nullable=True)   # rótulo curto (ex.: "Entrou", "Lançou caixa")
    detail = db.Column(db.String(300), nullable=True)              # alvo (mapa/registro)
    ip = db.Column(db.String(60), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, index=True)


class FiberFlag(db.Model):
    """v168 — caixa feita com fibra errada (só admin vê). Tabela nova: não altera record."""
    __tablename__ = "fiber_flag"
    id = db.Column(db.Integer, primary_key=True)
    map_id = db.Column(db.Integer, index=True, nullable=False)
    record_id = db.Column(db.Integer, index=True, nullable=False)
    note = db.Column(db.String(400), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    created_by = db.Column(db.String(120), nullable=True)
    resolved_at = db.Column(db.DateTime, nullable=True)
    resolved_by = db.Column(db.String(120), nullable=True)


class Expense(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    user = db.relationship("User", foreign_keys=[user_id], backref=db.backref("expenses", lazy=True))
    description = db.Column(db.String(255), nullable=False)
    category = db.Column(db.String(120), nullable=True)
    amount = db.Column(db.Float, nullable=False, default=0.0)
    date = db.Column(db.Date, nullable=False, default=date.today)

    paid = db.Column(db.Boolean, nullable=False, default=False)
    paid_at = db.Column(db.DateTime, nullable=True)
    paid_by = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=True)


    paid_by_user = db.relationship("User", foreign_keys=[paid_by], backref=db.backref("expenses_paid", lazy=True))
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)


class Payroll(db.Model):
    """Folha de pagamento gerada pelo admin para um splicer em um período."""
    id = db.Column(db.Integer, primary_key=True)
    # Splicer que vai receber
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    user = db.relationship("User", foreign_keys=[user_id], backref=db.backref("payrolls", lazy=True))
    # Período coberto
    start_date = db.Column(db.Date, nullable=False)
    end_date = db.Column(db.Date, nullable=False)
    # Projeto (opcional — pode ser global ou por projeto)
    project_id = db.Column(db.Integer, db.ForeignKey("project.id"), nullable=True)
    project = db.relationship("Project", backref=db.backref("payrolls", lazy=True))
    company = db.Column(db.String(120), nullable=True)
    # Totais calculados no momento da geração
    total_records = db.Column(db.Integer, default=0)
    total_splices = db.Column(db.Integer, default=0)
    total_amount_usd = db.Column(db.Float, default=0.0)
    # Prazo de pagamento em dias (copiado do projeto no momento da criação)
    payment_days = db.Column(db.Integer, default=30)
    # Data limite para pagamento
    due_date = db.Column(db.Date, nullable=True)
    # Status
    status = db.Column(db.String(20), default="pending")  # pending | paid | cancelled
    paid_at = db.Column(db.DateTime, nullable=True)
    paid_by = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=True)
    paid_by_user = db.relationship("User", foreign_keys=[paid_by], backref=db.backref("payrolls_paid", lazy=True))
    # Quem criou
    created_by = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=True)
    created_by_user = db.relationship("User", foreign_keys=[created_by], backref=db.backref("payrolls_created", lazy=True))
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    notes = db.Column(db.Text, nullable=True)
    # Custo real pago ao splicer (calculado com a modalidade dele)
    splicer_cost_usd = db.Column(db.Float, nullable=True)
    # Modalidade de pagamento usada no fechamento
    pricing_id = db.Column(db.Integer, db.ForeignKey("splicer_pricing.id"), nullable=True)
    pricing = db.relationship("SplicerPricing", foreign_keys=[pricing_id])
    plan_name = db.Column(db.String(120), nullable=True)  # snapshot do label da tabela

class SplicerPricing(db.Model):
    """Tabela de preços compartilhada por um ou mais splicers dentro de um projeto.

    Vários splicers podem ser atribuídos à mesma tabela via SplicerPricingAssignment.
    Cada splicer só pode ter uma tabela por projeto (enforced no assignment).
    """
    __tablename__ = "splicer_pricing"
    id = db.Column(db.Integer, primary_key=True)
    project_id = db.Column(db.Integer, db.ForeignKey("project.id"), nullable=False, index=True)
    project = db.relationship("Project", backref=db.backref("splicer_pricings", lazy=True))
    # Nome/rótulo da tabela (ex: "Padrão", "Sênior", "João Silva")
    label = db.Column(db.String(120), nullable=False)
    # Fusões inclusas por lançamento (sem cobrança)
    included_splices = db.Column(db.Integer, nullable=False, default=0)
    # Preços por dispositivo: {"OTE": 5.00, "CAN": 8.00, ...}
    device_prices_json = db.Column(db.Text, nullable=True)
    # Faixas de fusão: [{"min": 1, "max": null, "price": 2.50}, ...]
    tiers_json = db.Column(db.Text, nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    # Splicers atribuídos a esta tabela
    assignments = db.relationship("SplicerPricingAssignment", backref="pricing", lazy=True,
                                  cascade="all, delete-orphan")

    def get_tiers(self):
        try:
            return json.loads(self.tiers_json or "[]") or []
        except Exception:
            return []

    def get_device_prices(self) -> dict:
        try:
            return json.loads(self.device_prices_json or "{}") or {}
        except Exception:
            return {}

    def device_price_for(self, device_name: str) -> float:
        if not device_name:
            return 0.0
        prices = self.get_device_prices()
        key = device_name.strip().upper()
        for k, v in prices.items():
            if k.strip().upper() == key:
                return float(v or 0)
        return 0.0

    def price_for_splices(self, total_splices: int) -> float:
        included = int(self.included_splices or 0)
        charge = max(int(total_splices or 0) - included, 0)
        if charge == 0:
            return 0.0
        tiers = self.get_tiers()
        price_per = 0.0
        for t in sorted(tiers, key=lambda x: x.get("min", 0)):
            t_min = int(t.get("min", 0))
            t_max = t.get("max")
            if total_splices >= t_min and (t_max is None or total_splices <= int(t_max)):
                price_per = float(t.get("price", 0))
                break
        return charge * price_per

    def total_for_record(self, splices: int, device_name: str = "") -> float:
        return self.price_for_splices(splices) + self.device_price_for(device_name or "")


class SplicerPricingAssignment(db.Model):
    """Associa um splicer a uma tabela de preços dentro de um projeto.
    Um splicer só pode estar em UMA tabela por projeto.
    """
    __tablename__ = "splicer_pricing_assignment"
    id = db.Column(db.Integer, primary_key=True)
    pricing_id = db.Column(db.Integer, db.ForeignKey("splicer_pricing.id"), nullable=False, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False, index=True)
    user = db.relationship("User", backref=db.backref("pricing_assignments", lazy=True))
    project_id = db.Column(db.Integer, db.ForeignKey("project.id"), nullable=False, index=True)

    __table_args__ = (
        db.UniqueConstraint("user_id", "project_id", name="uq_spa_user_project"),
    )

class MontagemEntry(db.Model):
    """Lançamento diário de caixas montadas por um Montador (v122).

    O valor por caixa é copiado do projeto no momento do lançamento
    (unit_price_usd), então mudar o preço do projeto depois NÃO altera
    lançamentos antigos. Nome do montador, projeto e empresa também ficam
    guardados, para o histórico nunca se perder.
    user_id / project_id são inteiros simples (sem chave estrangeira no banco)
    para que excluir um projeto/empresa não apague nem trave estes registros.
    """
    __tablename__ = "montagem_entry"
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, nullable=False, index=True)
    montador_name = db.Column(db.String(120), nullable=True)
    project_id = db.Column(db.Integer, nullable=True, index=True)
    project_name = db.Column(db.String(200), nullable=True)
    company = db.Column(db.String(120), nullable=True)
    work_date = db.Column(db.Date, nullable=False, index=True)
    quantity = db.Column(db.Integer, nullable=False, default=0)
    unit_price_usd = db.Column(db.Float, nullable=False, default=0.0)
    total_usd = db.Column(db.Float, nullable=False, default=0.0)
    notes = db.Column(db.Text, nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, nullable=True)
    updated_by = db.Column(db.Integer, nullable=True)


class MontagemList(db.Model):
    """Lista de caixas para o montador (v123).

    Gerada no mapa (caixas selecionadas ainda não montadas), impressa em PDF,
    ticada à caneta e depois lida por foto com a IA. Na confirmação as caixas
    ficam marcadas como montadas e é criado um MontagemEntry para o montador.
    Só usa inteiros simples (sem chave estrangeira) para nunca travar exclusões.
    """
    __tablename__ = "montagem_list"
    id = db.Column(db.Integer, primary_key=True)
    code = db.Column(db.String(30), nullable=True, index=True)
    map_id = db.Column(db.Integer, nullable=True, index=True)
    map_name = db.Column(db.String(200), nullable=True)
    company = db.Column(db.String(120), nullable=True)
    project_id = db.Column(db.Integer, nullable=True)
    montador_user_id = db.Column(db.Integer, nullable=True, index=True)
    montador_name = db.Column(db.String(120), nullable=True)
    status = db.Column(db.String(20), nullable=False, default="aberta")  # aberta | concluida | cancelada
    record_ids_json = db.Column(db.Text, nullable=True)   # ordem das linhas do PDF
    result_json = db.Column(db.Text, nullable=True)       # última leitura da IA
    notes = db.Column(db.Text, nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    created_by = db.Column(db.Integer, nullable=True)
    processed_at = db.Column(db.DateTime, nullable=True)
    entry_ids_json = db.Column(db.Text, nullable=True)    # lançamentos de montagem gerados

    def record_ids(self):
        try:
            return [int(x) for x in json.loads(self.record_ids_json or "[]")]
        except Exception:
            return []

    def entry_ids(self):
        try:
            return [int(x) for x in json.loads(self.entry_ids_json or "[]")]
        except Exception:
            return []


# =====================================================================
# v123 — LISTAS DE MONTAGEM (mapa → PDF para ticar → foto lida pela IA → lançamento)
# =====================================================================
class MontagemListPhoto(db.Model):
    """Foto do relatório ticado (comprovante), comprimida em JPEG."""
    __tablename__ = "montagem_list_photo"
    id = db.Column(db.Integer, primary_key=True)
    list_id = db.Column(db.Integer, nullable=False, index=True)
    content_type = db.Column(db.String(60), nullable=True)
    data = deferred(db.Column(db.LargeBinary, nullable=False))
    uploaded_by = db.Column(db.String(120), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)


# =====================================================================
# v135 — PEDIDO DE MATERIAL (seleciona caixas no mapa → PDF com splitters e caixas a pedir)
# Só cria a tabela material_request (se não existir). Não altera nenhum dado existente.
# =====================================================================
class MaterialRequest(db.Model):
    __tablename__ = "material_request"
    id = db.Column(db.Integer, primary_key=True)
    code = db.Column(db.String(30), nullable=True, index=True)
    map_id = db.Column(db.Integer, nullable=True, index=True)
    map_name = db.Column(db.String(200), nullable=True)
    company = db.Column(db.String(120), nullable=True)
    project_id = db.Column(db.Integer, nullable=True)
    record_ids_json = db.Column(db.Text, nullable=True)
    notes = db.Column(db.Text, nullable=True)
    status = db.Column(db.String(20), nullable=False, default="aberto")  # aberto | cancelado
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    created_by = db.Column(db.Integer, nullable=True)
    created_by_name = db.Column(db.String(120), nullable=True)

    def record_ids(self):
        try:
            return [int(x) for x in json.loads(self.record_ids_json or "[]")]
        except Exception:
            return []
