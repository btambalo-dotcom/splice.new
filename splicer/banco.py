"""Prepara o banco quando o sistema liga: cria tabelas e colunas que faltam. Nunca apaga dados."""
import os
import secrets
from sqlalchemy import text, inspect
from .base import app, db
from .modelos import CompanyMap, DeviceType, FiberFlag, PhotoHash, Record, RecordPhoto, User, _pw_is_hash


def ensure_db_schema():
    """Best-effort schema updates (no destructive changes)."""
    try:
        insp = inspect(db.engine)
        cols = {c["name"] for c in insp.get_columns("record_photo")}
    except Exception:
        cols = set()

    needed = {
        "r2_key": "VARCHAR(512)",
        "r2_thumb_key": "VARCHAR(512)",
        "size_bytes": "INTEGER",
    }

    dialect = getattr(db.engine.dialect, "name", "").lower()
    for col, coltype in needed.items():
        if col in cols:
            continue
        try:
            if dialect == "postgresql":
                db.session.execute(text(f'ALTER TABLE record_photo ADD COLUMN IF NOT EXISTS {col} {coltype}'))
            else:
                # SQLite: no IF NOT EXISTS on older versions; we already checked.
                db.session.execute(text(f'ALTER TABLE record_photo ADD COLUMN {col} {coltype}'))
            db.session.commit()
        except Exception:
            db.session.rollback()

# --------- DB init & migrations simples ---------
with app.app_context():
    db.create_all()
    ensure_db_schema()

    # ── Migração crítica das colunas novas do user ──
    # DEVE rodar ANTES de qualquer User.query para evitar
    # "column does not exist" no PostgreSQL (Render/Gunicorn)
    try:
        _insp = inspect(db.engine)
        _existing_user_cols = [c["name"] for c in _insp.get_columns("user")]

        def _ensure_user_col(col, typ, default_sql):
            if col not in _existing_user_cols:
                try:
                    db.session.execute(text(f'ALTER TABLE "user" ADD COLUMN {col} {typ}'))
                    db.session.execute(text(f'UPDATE "user" SET {col} = {default_sql} WHERE {col} IS NULL'))
                    db.session.commit()
                except Exception:
                    db.session.rollback()

        _ensure_user_col("is_active",          "BOOLEAN", "TRUE")
        _ensure_user_col("can_access_expenses", "BOOLEAN", "FALSE")
        _ensure_user_col("can_view_values",     "BOOLEAN", "TRUE")
        _ensure_user_col("is_master_owner",     "BOOLEAN", "FALSE")
        _ensure_user_col("is_montador",         "BOOLEAN", "FALSE")  # v122
        _ensure_user_col("can_montagem",        "BOOLEAN", "FALSE")  # v133
        _ensure_user_col("is_construcao",       "BOOLEAN", "FALSE")  # v162
        _ensure_user_col("last_login",         "TIMESTAMP", "NULL")  # v173
    except Exception:
        pass

    # ── v122 Montador: só ADICIONA coluna no projeto (nunca apaga/altera dados) ──
    try:
        _insp_m = inspect(db.engine)
        _proj_cols = [c["name"] for c in _insp_m.get_columns("project")]
        if "montador_box_price_usd" not in _proj_cols:
            db.session.execute(text('ALTER TABLE "project" ADD COLUMN montador_box_price_usd DOUBLE PRECISION'))
            db.session.commit()
    except Exception:
        db.session.rollback()
    # A tabela montagem_entry é criada pelo db.create_all() (só cria se não existir).

    # garante usuário padrão
    # v207: só em banco SEM nenhum administrador, e com senha própria (nunca mais admin/admin).
    if not User.query.filter_by(is_admin=True).first() and not User.query.filter_by(username="admin").first():
        _first_pw = (os.environ.get("ADMIN_PASSWORD") or "").strip()
        if not _first_pw:
            _first_pw = secrets.token_urlsafe(9)
            print(f"[v207] primeiro administrador criado: usuario admin, senha {_first_pw}", flush=True)
        _adm = User(username="admin", is_admin=True, splicer_name="ADMIN")
        _adm.set_password(_first_pw)
        db.session.add(_adm)
        db.session.commit()

    # v207 — criptografa as senhas que ainda estão em texto puro. Tudo ou nada; as senhas continuam as mesmas.
    try:
        _plain = [u for u in User.query.all() if not _pw_is_hash(u.password)]
        for _u in _plain:
            _raw = _u.password or ""
            _u.set_password(_raw)
            if not _u.check_password(_raw):
                raise RuntimeError(f"conferencia da senha falhou (usuario id {_u.id})")
        db.session.commit()
        if _plain:
            print(f"[v207] {len(_plain)} senhas criptografadas", flush=True)
    except Exception as _epw:
        db.session.rollback()
        print("[v207] ERRO ao criptografar senhas:", repr(_epw), flush=True)

    # v200 — correção pontual idempotente: 67P porta 3 = fibra 15 (tabela 07.07.09),
    # a flag tinha "certo 14" por erro de análise. Só age se achar o valor errado.
    try:
        for _ff in FiberFlag.query.all():
            if _ff.note and "67P 3" in _ff.note and "certo 14" in _ff.note:
                _ff.note = _ff.note.replace("certo 14", "certo 15")
        db.session.commit()
    except Exception:
        db.session.rollback()

    # v205 — correção pontual dos lançamentos de 21/12/2026 do FDH_06 (LUMUS):
    # eram 10 caixas e havia 11 lançamentos (4 em dobro, 3 caixas sem lançamento).
    # Roda UMA vez: só se os 11 lançamentos e as 37 fotos estiverem exatamente como conferidos.
    # Nenhuma foto é apagada; só o lançamento repetido 2812 é removido.
    try:
        _N5 = lambda *p: " / ".join(f"OLT07_{x}_SBNGFL" for x in p)
        _plan5 = {  # id: (nome antigo, nome do projeto, fotos, coordenada nova ou None)
            2804: ("SBNG_007_FDH_006 OLT08_88P_1S", _N5("88P_1S", "88P_2S"), [6270, 6271, 6272], None),
            2806: ("SBNG_007_FDH_006_OLT08_88P_3S", _N5("88P_3S", "88P_4S"), [6273, 6274, 6275], None),
            2807: ("OLT08_88P_6S", _N5("88P_5S", "88P_6S"), [6276, 6277, 6278, 6279], None),
            2805: ("OLT 88P 1S", _N5("89P_1S"), [6280, 6281, 6282, 6283], (27.513786, -81.488597)),
            2809: ("SBNG_007_FDH_006 OLT08_88P_2S", _N5("89P_2S", "89P_3S"), [6284, 6285, 6286, 6287], None),
            2811: ("SBNG_007_FDH_006 OLT08_88P_4S", _N5("89P_4S", "89P_5S"), [6288, 6289, 6290], None),
            2808: ("SBNG_007_FDH_006 OLT08_88P_6S", _N5("89P_6S"), [6291, 6292, 6293, 6294, 6295], (27.513815, -81.487705)),
            2813: ("SBNG_007_FDH_006 OLT08_88P_7S", _N5("89P_7S", "89P_8S"), [6296, 6297, 6298, 6299], None),
            2810: ("OLT 88P 2S", _N5("90P_1S", "90P_2S"), [6300, 6301, 6302, 6303], (27.512036, -81.487649)),
            2814: ("SBNG_007_FDH_006_OLT08_90P_4S", _N5("90P_4S"), [6304, 6305, 6306], None),
        }
        _dup5 = db.session.get(Record, 2812)
        if _dup5 is not None and _dup5.device == "OLT08_88P_7S" and _dup5.map == "SBNG_007_FDH_06":
            _ids5 = list(_plan5) + [2812]
            _recs5 = {r.id: r for r in Record.query.filter(Record.id.in_(_ids5)).all()}
            _phs5 = {p.id: p for p in RecordPhoto.query.filter(RecordPhoto.record_id.in_(_ids5)).all()}
            _want5 = {pid for v in _plan5.values() for pid in v[2]}
            _ok5 = (len(_recs5) == 11 and set(_phs5) == _want5
                    and all(r.project_id == 9 and r.map == "SBNG_007_FDH_06" and r.type == "OTE"
                            and not r.test_done and float(r.total_usd or 0) == 50.0 for r in _recs5.values())
                    and all(_recs5[i].device == v[0] for i, v in _plan5.items()))
            if not _ok5:
                print("[v205] FDH_06: dados diferentes do conferido, nada foi alterado", flush=True)
            else:
                for _rid5, (_old5, _new5, _pids5, _xy5) in _plan5.items():
                    _r5 = _recs5[_rid5]
                    _r5.device = _new5
                    if _xy5:
                        _r5.latitude, _r5.longitude = _xy5
                    for _pid5 in _pids5:
                        RecordPhoto.query.filter(RecordPhoto.id == _pid5).update(
                            {RecordPhoto.record_id: _rid5}, synchronize_session=False)
                    # subida: vale o que as fotos da própria caixa mostram
                    _pl5 = [_phs5[p] for p in _pids5 if (_phs5[p].filename or "").startswith("placed__")]
                    _r5.is_placed = bool(_pl5)
                    _r5.placed_by = "JOAO" if _pl5 else None
                    _r5.placed_at = min((p.created_at for p in _pl5 if p.created_at), default=None)
                db.session.flush()
                if RecordPhoto.query.filter(RecordPhoto.record_id == 2812).count() != 0:
                    raise RuntimeError("2812 ainda tem foto")
                Record.query.filter(Record.id == 2812).delete(synchronize_session=False)
                db.session.commit()
                print("[v205] FDH_06: 10 caixas corrigidas, 37 fotos realocadas, 2812 removido", flush=True)
    except Exception as _e5:
        db.session.rollback()
        print("[v205] FDH_06 correcao ERRO:", repr(_e5), flush=True)

    # v206 — pedido do Bruno (27/12/2026): apagar os 10 lançamentos do FDH_06 de 21/12 (serão relançados)
    # e o mapa FDH_06 repetido do projeto WIRED 3 (id 37). O mapa do LUMUS (id 38) fica.
    # Travado nos IDs e nomes exatos: nunca apaga lançamento novo.
    try:
        _del6 = {2804: "88P_1S 88P_2S", 2805: "89P_1S", 2806: "88P_3S 88P_4S", 2807: "88P_5S 88P_6S",
                 2808: "89P_6S", 2809: "89P_2S 89P_3S", 2810: "90P_1S 90P_2S", 2811: "89P_4S 89P_5S",
                 2813: "89P_7S 89P_8S", 2814: "90P_4S"}
        _del6 = {k: " / ".join(f"OLT07_{x}_SBNGFL" for x in v.split()) for k, v in _del6.items()}
        _rs6 = Record.query.filter(Record.id.in_(list(_del6))).all()
        if _rs6:
            _pids6 = [p for (p,) in db.session.query(RecordPhoto.id).filter(RecordPhoto.record_id.in_(list(_del6))).all()]
            if (len(_rs6) == 10 and set(_pids6) == set(range(6270, 6307))
                    and all(r.device == _del6[r.id] and r.map == "SBNG_007_FDH_06" and r.project_id == 9 for r in _rs6)):
                PhotoHash.query.filter(PhotoHash.photo_id.in_(_pids6)).delete(synchronize_session=False)
                RecordPhoto.query.filter(RecordPhoto.id.in_(_pids6)).delete(synchronize_session=False)
                Record.query.filter(Record.id.in_(list(_del6))).delete(synchronize_session=False)
                db.session.commit()
                print("[v206] FDH_06: 10 lancamentos e 37 fotos apagados", flush=True)
            else:
                print("[v206] FDH_06: dados diferentes do conferido, nada apagado", flush=True)
        _m37 = db.session.get(CompanyMap, 37)
        _m38 = db.session.get(CompanyMap, 38)
        if (_m37 is not None and _m37.name == "SBNG_007_FDH_06" and _m37.project_id == 6
                and _m38 is not None and _m38.name == "SBNG_007_FDH_06" and _m38.project_id == 9
                and Record.query.filter(Record.map == "SBNG_007_FDH_06", Record.project_id == 6).count() == 0):
            db.session.delete(_m37)
            db.session.commit()
            print("[v206] mapa FDH_06 repetido (id 37, WIRED 3) apagado", flush=True)
    except Exception as _e206:
        db.session.rollback()
        print("[v206] ERRO:", repr(_e206), flush=True)

    # migração simples de colunas (funciona tanto em SQLite quanto em Postgres)
    def ensure(table, col, typ):
        """Garante que uma coluna exista na tabela informada."""
        inspector = inspect(db.engine)
        existing = [c["name"] for c in inspector.get_columns(table)]
        if col not in existing:
            # Em Postgres, usar aspas duplas no nome da tabela evita problemas de case
            db.session.execute(text(f'ALTER TABLE "{table}" ADD COLUMN {col} {typ}'))
            db.session.commit()

    ensure("record", "company", "VARCHAR(120)")
    ensure("device_type", "company", "VARCHAR(120)")
    ensure("splice_tier", "company", "VARCHAR(120)")
    ensure("record", "project_id", "INTEGER")
    ensure("record", "map_role", "VARCHAR(10)")
    ensure("record", "included_splices_applied", "INTEGER")
    ensure("record", "test_levels", "TEXT")
    ensure("record", "test_done", "BOOLEAN")
    ensure("record", "test_date", "TIMESTAMP")
    ensure("record", "test1577_levels", "TEXT")
    ensure("record", "test1577_date", "TIMESTAMP")
    ensure("record", "latitude", "DOUBLE PRECISION")
    ensure("record", "longitude", "DOUBLE PRECISION")
    ensure("record", "device_info", "VARCHAR(255)")
    ensure("record", "ft_in", "VARCHAR(120)")
    ensure("record", "ft_out", "VARCHAR(120)")
    ensure("record", "can_cable_count", "INTEGER")
    ensure("record", "can_cables_json", "TEXT")
    ensure("record", "section", "VARCHAR(120)")
    ensure("record", "geo_address", "VARCHAR(255)")
    ensure("record", "pon_name", "VARCHAR(120)")
    ensure("record", "splitter_name", "VARCHAR(120)")
    ensure("record", "source_from", "VARCHAR(120)")
    ensure("record", "source_out", "VARCHAR(120)")
    ensure("record", "ote_label", "VARCHAR(120)")
    ensure("record", "port_label", "VARCHAR(120)")
    ensure("record", "is_placed", "BOOLEAN")
    ensure("record", "placed_by", "VARCHAR(120)")
    ensure("record", "placed_at", "TIMESTAMP")
    # v123 — modelo da caixa + montagem (só ADICIONA colunas)
    ensure("record", "box_model", "VARCHAR(120)")
    ensure("record", "mont_done_at", "TIMESTAMP")
    ensure("record", "mont_done_by", "VARCHAR(120)")
    ensure("record", "mont_list_id", "INTEGER")
    # v138 — feito por outra empresa (só ADICIONA coluna)
    ensure("record", "other_company", "BOOLEAN")
    # v139 — falta splitter (só ADICIONA colunas)
    ensure("record", "missing_splitter", "VARCHAR(200)")
    ensure("record", "missing_at", "TIMESTAMP")
    ensure("record", "missing_by", "VARCHAR(120)")
    ensure("device_type", "project_id", "INTEGER")
    ensure("device_type", "value_meio_usd", "DOUBLE PRECISION")
    ensure("device_type", "value_ponta_usd", "DOUBLE PRECISION")
    ensure("device_type", "is_ribbon", "BOOLEAN")
    ensure("device_type", "ribbon_price_usd", "DOUBLE PRECISION")
    ensure("record", "ribbon_count", "INTEGER")
    ensure("record", "is_active", "BOOLEAN")
    ensure("record", "billing_codes_json", "TEXT")
    ensure("device_type", "billing_code", "VARCHAR(30)")
    ensure("device_type", "billing_code_meio", "VARCHAR(30)")
    ensure("device_type", "billing_code_ponta", "VARCHAR(30)")
    ensure("splice_tier", "code_splice", "VARCHAR(30)")
    # HourlyRate e HourRecord sao criados pelo db.create_all() automaticamente
    # mas caso as tabelas ja existam precisamos garantir as colunas
    try:
        db.create_all()
    except Exception:
        pass
    ensure("hour_record", "map_name", "VARCHAR(200)")
    # Garante FALSE como padrão para is_ribbon em registros existentes (NULL -> FALSE)
    try:
        db.session.execute(text('UPDATE device_type SET is_ribbon = FALSE WHERE is_ribbon IS NULL'))
        db.session.commit()
    except Exception:
        db.session.rollback()

    # Recalcula precos de lancamentos ribbon com total zerado
    try:
        ribbon_types = DeviceType.query.filter(DeviceType.is_ribbon == True).all()
        ribbon_names = {dt.name.lower(): dt for dt in ribbon_types}
        if ribbon_names:
            broken = Record.query.filter(Record.total_usd == 0.0).all()
            changed = False
            for rec in broken:
                rtype = (rec.type or "").lower().strip()
                dt = ribbon_names.get(rtype)
                if not dt:
                    continue
                rcount = rec.ribbon_count or (int(rec.splices or 0) if (rec.splices or 0) > 0 else None)
                if rcount and dt.ribbon_price_usd:
                    price_fitas = float(rcount) * float(dt.ribbon_price_usd)
                    price_enc = float(dt.value_usd or 0.0)
                    rec.price_splices_usd = price_fitas
                    rec.price_device_usd = price_enc
                    rec.total_usd = price_fitas + price_enc
                    rec.ribbon_count = rcount
                    rec.splices = 0
                    changed = True
            if changed:
                db.session.commit()
    except Exception:
        db.session.rollback()
    ensure("splice_tier", "project_id", "INTEGER")
    ensure("company_map", "project_id", "INTEGER")
    ensure("company_map", "mid_end_enabled", "BOOLEAN")
    ensure("company_map", "included_splices_meio", "INTEGER")
    ensure("company_map", "included_splices_ponta", "INTEGER")
    ensure("company_map", "section_colors_json", "TEXT")
    ensure("company_map", "photo_create_enabled", "BOOLEAN")
    ensure("company_map", "is_active", "BOOLEAN DEFAULT TRUE")
    # Tabelas novas — criadas pelo db.create_all() mas ensure garante colunas extras
    try:
        db.session.execute(text('''
            CREATE TABLE IF NOT EXISTS service_code (
                id SERIAL PRIMARY KEY,
                code VARCHAR(30) NOT NULL,
                description VARCHAR(255) NOT NULL,
                unit_price FLOAT DEFAULT 0.0,
                owner_price FLOAT,
                by_quantity BOOLEAN DEFAULT TRUE,
                company VARCHAR(120),
                project_id INTEGER REFERENCES project(id)
            )
        '''))
        db.session.execute(text('''
            CREATE TABLE IF NOT EXISTS service_entry (
                id SERIAL PRIMARY KEY,
                company VARCHAR(120),
                project_id INTEGER REFERENCES project(id),
                map_name VARCHAR(200),
                splicer VARCHAR(120),
                entry_date TIMESTAMP,
                created_at TIMESTAMP DEFAULT NOW(),
                service_code_id INTEGER REFERENCES service_code(id),
                code VARCHAR(30),
                description VARCHAR(255),
                quantity FLOAT DEFAULT 1.0,
                unit_price FLOAT DEFAULT 0.0,
                total_usd FLOAT DEFAULT 0.0,
                notes VARCHAR(255)
            )
        '''))
        db.session.commit()
    except Exception:
        db.session.rollback()
    ensure("user", "is_master_owner", "BOOLEAN")
    ensure("splice_tier", "owner_price_per_splice_usd", "DOUBLE PRECISION")
    ensure("device_type", "owner_value_usd", "DOUBLE PRECISION")
    ensure("device_type", "owner_value_meio_usd", "DOUBLE PRECISION")
    ensure("device_type", "owner_value_ponta_usd", "DOUBLE PRECISION")
    ensure("record_photo", "thumb_data", "BYTEA")
    ensure("record_photo", "thumb_content_type", "VARCHAR(100)")
    ensure("record_photo", "is_test", "BOOLEAN")
    ensure("project", "company", "VARCHAR(120)")
    ensure("project", "name", "VARCHAR(200)")
    ensure("project", "included_splices", "INTEGER")
    ensure("company_config", "invoice_address", "TEXT")
    ensure("system_config", "geoapify_api_key", "VARCHAR(255)")
    ensure("system_config", "board_header", "VARCHAR(120)")
    ensure("user", "is_admin", "BOOLEAN")
    ensure("user", "splicer_name", "VARCHAR(120)")
    ensure("user", "is_company_owner", "BOOLEAN")
    ensure("user", "is_active", "BOOLEAN")
    ensure("user", "can_access_expenses", "BOOLEAN")
    ensure("user", "can_view_values", "BOOLEAN")
    ensure("project", "payment_days", "INTEGER")
    ensure("expense", "paid", "BOOLEAN")
    ensure("expense", "paid_at", "TIMESTAMP")
    ensure("expense", "paid_by", "INTEGER")
    ensure("invoice", "created_by", "INTEGER")
    ensure("invoice", "pdf_filename", "VARCHAR(255)")
    ensure("invoice", "pdf_content_type", "VARCHAR(100)")
    ensure("invoice", "pdf_data", "BYTEA" if 'postgres' in db.engine.name else "BLOB")

    # ── Tabelas de preços de splicers ──
    try:
        _insp2 = inspect(db.engine)
        _tables_now = _insp2.get_table_names()
        # Garante coluna pricing_id no payroll (troca de plan_id antigo)
        if "payroll" in _tables_now:
            _pr_cols = {c["name"] for c in _insp2.get_columns("payroll")}
            for _col, _typ in [
                ("splicer_cost_usd", "DOUBLE PRECISION"),
                ("pricing_id", "INTEGER"),
                ("plan_name", "VARCHAR(120)"),
            ]:
                if _col not in _pr_cols:
                    try:
                        db.session.execute(text(f'ALTER TABLE "payroll" ADD COLUMN {_col} {_typ}'))
                        db.session.commit()
                    except Exception:
                        db.session.rollback()
    except Exception:
        pass

    # garante valor padrão para despesas antigas
    try:
        db.session.execute(text('UPDATE "expense" SET paid = 0 WHERE paid IS NULL'))
        db.session.commit()
    except Exception:
        pass

    # garante valores padrão para novas colunas de permissão de usuários
    try:
        db.session.execute(text('UPDATE "user" SET is_active = 1 WHERE is_active IS NULL'))
        db.session.execute(text('UPDATE "user" SET can_access_expenses = 0 WHERE can_access_expenses IS NULL'))
        db.session.execute(text('UPDATE "user" SET can_view_values = 1 WHERE can_view_values IS NULL'))
        db.session.commit()
    except Exception:
        pass
