import base64
import hashlib
import html
import io
import json
import os
import re
import sqlite3
import unicodedata
from datetime import date, datetime
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import plotly.express as px
import requests
import streamlit as st

try:
    import yfinance as yf
    YFINANCE_OK = True
except Exception:
    YFINANCE_OK = False


# ==============================================================================
# CONFIGURAÇÃO DA PÁGINA & CSS (Sem barra lateral e sem controles superiores)
# ==============================================================================
TZ_BR = ZoneInfo("America/Campo_Grande")
DB_DEFAULT_NAME = "investimentos.db"

CLASSES_ATIVOS = [
    "Ação - Dividendos",
    "Ação - Crescimento",
    "FII",
    "Fiagro",
    "ETF",
    "BDR",
    "Renda Fixa / Outros",
]

TIPOS_PROVENTOS = [
    "Dividendo",
    "JCP (Líquido)",
    "Rendimento FII/Fiagro",
    "Amortização",
    "Restituição de Capital",
    "Outros",
]

RISCOS_OPCOES = ["", "Baixo", "Moderado", "Alto"]

st.set_page_config(
    page_title="Controle de Investimentos",
    page_icon="📈",
    layout="wide",
    initial_sidebar_state="collapsed",
)

st.markdown(
    """
    <style>
        /* Remove totalmente a barra lateral esquerda e o botão de expandir */
        [data-testid="stSidebar"],
        [data-testid="stSidebarNav"],
        [data-testid="collapsedControl"],
        [data-testid="stSidebarCollapsedControl"],
        section[data-testid="stSidebar"] {
            display: none !important;
            visibility: hidden !important;
            width: 0 !important;
            min-width: 0 !important;
        }

        /* Remove barra/controles superiores e rodapé padrão do Streamlit */
        header[data-testid="stHeader"],
        header,
        [data-testid="stToolbar"],
        [data-testid="stAppToolbar"],
        [data-testid="stDecoration"],
        [data-testid="stStatusWidget"],
        #MainMenu,
        footer {
            display: none !important;
            visibility: hidden !important;
            height: 0 !important;
            min-height: 0 !important;
        }

        /* Ajusta margens superiores para encaixar título + botão Sair */
        .block-container {
            padding-top: 1.0rem !important;
            padding-bottom: 2.0rem !important;
            max-width: 1440px !important;
        }

        /* Visual limpo para cards de métricas */
        div[data-testid="stMetric"] {
            background-color: rgba(128, 128, 128, 0.07);
            border: 1px solid rgba(128, 128, 128, 0.18);
            border-radius: 10px;
            padding: 12px 14px;
        }

        /* Abas alinhadas e legíveis */
        button[data-baseweb="tab"] {
            font-weight: 600;
            padding-left: 14px;
            padding-right: 14px;
        }

        /* Destaque imediato da posição na Data COM */
        .datacom-box {
            background-color: rgba(46, 134, 222, 0.10);
            border-left: 4px solid #2e86de;
            border-radius: 8px;
            padding: 10px 14px;
            margin: 6px 0 12px 0;
        }
        .datacom-box-warn {
            background-color: rgba(243, 156, 18, 0.12);
            border-left: 4px solid #f39c12;
            border-radius: 8px;
            padding: 10px 14px;
            margin: 6px 0 12px 0;
        }
    </style>
    """,
    unsafe_allow_html=True,
)


# ==============================================================================
# SECRETS & HELPERS GERAIS
# ==============================================================================
def _get_secret(*keys, default=""):
    for k in keys:
        try:
            if k in st.secrets and st.secrets[k] not in (None, ""):
                return str(st.secrets[k]).strip()
        except Exception:
            pass
        val = os.getenv(k)
        if val not in (None, ""):
            return str(val).strip()
    return default


def now_br():
    return datetime.now(TZ_BR)


def _is_valid_num(val):
    if val is None:
        return False
    try:
        f = float(val)
        return not (np.isnan(f) or np.isinf(f))
    except Exception:
        return False


def fmt_brl(valor, casas=2):
    if not _is_valid_num(valor):
        return "—"
    s = f"{float(valor):,.{casas}f}"
    return "R$ " + s.replace(",", "X").replace(".", ",").replace("X", ".")


def fmt_pct(valor, casas=2):
    if not _is_valid_num(valor):
        return "—"
    s = f"{float(valor):,.{casas}f}%"
    return s.replace(",", "X").replace(".", ",").replace("X", ".")


def fmt_num(valor, casas=2):
    if not _is_valid_num(valor):
        return "—"
    s = f"{float(valor):,.{casas}f}"
    return s.replace(",", "X").replace(".", ",").replace("X", ".")


def fmt_int(valor):
    if not _is_valid_num(valor):
        return "—"
    return f"{int(round(float(valor)))}"


def fmt_data_br(data_str):
    if not data_str or str(data_str).strip() in ("", "None", "nan", "NaT"):
        return "—"
    try:
        return datetime.strptime(str(data_str)[:10], "%Y-%m-%d").strftime("%d/%m/%Y")
    except Exception:
        return str(data_str)


def norm_ticker(t):
    if not t:
        return ""
    return re.sub(r"[^A-Z0-9]", "", str(t).upper().strip())


def sugerir_classe_ticker(ticker):
    t = norm_ticker(ticker)
    if t.endswith("11"):
        return "FII"
    if t.endswith(("34", "35", "39")):
        return "BDR"
    if t.endswith(("3", "4", "5", "6")):
        return "Ação - Dividendos"
    return "Renda Fixa / Outros"


def _strip_accents_lower(text):
    s = unicodedata.normalize("NFKD", str(text))
    s = "".join(ch for ch in s if not unicodedata.combining(ch))
    return re.sub(r"[^a-z0-9]+", " ", s.lower()).strip()


def _parse_br_num(val):
    if val is None:
        return np.nan
    s = str(val).strip()
    if s in ("", "-", "—", "N/A", "nan", "None"):
        return np.nan
    s = s.replace("R$", "").replace("%", "").replace("\xa0", "").replace(" ", "")
    if "," in s and "." in s:
        if s.rfind(",") > s.rfind("."):
            s = s.replace(".", "").replace(",", ".")
        else:
            s = s.replace(",", "")
    elif "," in s:
        s = s.replace(",", ".")
    try:
        return float(s)
    except Exception:
        return np.nan


def get_db_path():
    return _get_secret("DB_FILENAME", "DB_PATH", default=DB_DEFAULT_NAME)


def get_github_config():
    token = _get_secret("GITHUB_TOKEN", "GH_TOKEN")
    repo = _get_secret("GITHUB_REPO", "REPO_DADOS", "GITHUB_DATA_REPO")
    owner = _get_secret("GITHUB_OWNER", "GITHUB_USER")
    if repo and "/" not in repo and owner:
        repo = f"{owner}/{repo}"
    branch = _get_secret("GITHUB_BRANCH", default="main")
    file_path = _get_secret("GITHUB_DB_PATH", "DB_FILENAME", default=DB_DEFAULT_NAME)
    return {
        "token": token,
        "repo": repo,
        "branch": branch,
        "file_path": file_path,
        "ativo": bool(token and repo and "/" in repo),
    }


def get_brapi_key():
    key_session = st.session_state.get("brapi_api_key_runtime", "").strip()
    if key_session:
        return key_session
    return _get_secret("BRAPI_API_KEY", "BRAPI_TOKEN", default="")


# ==============================================================================
# AUTENTICAÇÃO
# ==============================================================================
def verificar_login():
    senha_cfg = _get_secret("APP_PASSWORD", "PASSWORD", "SENHA", "SENHA_APP")
    if not senha_cfg:
        st.warning(
            "Configure `APP_PASSWORD` em **Settings → Secrets** no Streamlit Cloud "
            "para ativar o bloqueio por senha."
        )
        return True

    if st.session_state.get("autenticado", False):
        return True

    _, col_c, _ = st.columns([1.2, 1.3, 1.2])
    with col_c:
        st.markdown("<div style='height: 60px;'></div>", unsafe_allow_html=True)
        st.markdown(
            "<h2 style='text-align:center; margin-bottom:4px;'>📈 Controle de Investimentos</h2>"
            "<p style='text-align:center; opacity:0.75; margin-bottom:20px;'>Acesso restrito</p>",
            unsafe_allow_html=True,
        )
        with st.form("form_login", clear_on_submit=False):
            senha_digitada = st.text_input("Senha de acesso", type="password", placeholder="Digite sua senha")
            entrar = st.form_submit_button("Entrar", use_container_width=True, type="primary")
            if entrar:
                hash_in = hashlib.sha256(senha_digitada.encode("utf-8")).hexdigest()
                hash_ok = hashlib.sha256(senha_cfg.encode("utf-8")).hexdigest()
                if hash_in == hash_ok:
                    st.session_state["autenticado"] = True
                    st.rerun()
                else:
                    st.error("Senha incorreta.")
    return False


# ==============================================================================
# SINCRONIZAÇÃO COM GITHUB (API Contents)
# ==============================================================================
def github_pull_db(db_local_path=None):
    cfg = get_github_config()
    if not cfg["ativo"]:
        return False, "Sincronização GitHub não configurada (verifique GITHUB_TOKEN e GITHUB_REPO em Secrets)."
    if db_local_path is None:
        db_local_path = get_db_path()

    url = f"https://api.github.com/repos/{cfg['repo']}/contents/{cfg['file_path']}?ref={cfg['branch']}"
    headers = {
        "Authorization": f"Bearer {cfg['token']}",
        "Accept": "application/vnd.github+json",
    }
    try:
        resp = requests.get(url, headers=headers, timeout=20)
        if resp.status_code == 404:
            return False, f"Arquivo `{cfg['file_path']}` ainda não existe em `{cfg['repo']}`. Um novo banco será criado localmente."
        if resp.status_code != 200:
            return False, f"Erro HTTP {resp.status_code} ao baixar do GitHub: {resp.text[:180]}"

        data = resp.json()
        content_b64 = data.get("content", "")
        sha = data.get("sha", "")
        if not content_b64:
            download_url = data.get("download_url")
            if download_url:
                r2 = requests.get(download_url, headers=headers, timeout=25)
                if r2.status_code != 200:
                    return False, f"Erro ao baixar arquivo do GitHub: HTTP {r2.status_code}"
                raw = r2.content
            else:
                return False, "Resposta vazia da API do GitHub."
        else:
            raw = base64.b64decode(content_b64)

        tmp_path = db_local_path + ".tmp"
        with open(tmp_path, "wb") as f:
            f.write(raw)

        con_test = sqlite3.connect(tmp_path)
        res = con_test.execute("PRAGMA integrity_check;").fetchone()
        con_test.close()
        if not res or res[0] != "ok":
            os.remove(tmp_path)
            return False, "Arquivo baixado do GitHub não é um SQLite válido."

        os.replace(tmp_path, db_local_path)
        st.session_state["github_db_sha"] = sha
        st.session_state["ultima_sync"] = now_br().strftime("%d/%m/%Y %H:%M:%S")
        return True, f"Banco sincronizado de `{cfg['repo']}` em {st.session_state['ultima_sync']}."
    except Exception as e:
        return False, f"Falha na sincronização (download): {e}"


def github_push_db(mensagem="Atualização automática via Streamlit", db_local_path=None):
    cfg = get_github_config()
    if not cfg["ativo"]:
        return False, "GitHub não configurado — alterações salvas localmente."
    if db_local_path is None:
        db_local_path = get_db_path()
    if not os.path.exists(db_local_path):
        return False, "Banco local não encontrado."

    url = f"https://api.github.com/repos/{cfg['repo']}/contents/{cfg['file_path']}"
    headers = {
        "Authorization": f"Bearer {cfg['token']}",
        "Accept": "application/vnd.github+json",
    }
    try:
        sha = st.session_state.get("github_db_sha")
        r_meta = requests.get(f"{url}?ref={cfg['branch']}", headers=headers, timeout=15)
        if r_meta.status_code == 200:
            sha = r_meta.json().get("sha", sha)

        with open(db_local_path, "rb") as f:
            encoded = base64.b64encode(f.read()).decode("utf-8")

        payload = {
            "message": mensagem,
            "content": encoded,
            "branch": cfg["branch"],
        }
        if sha:
            payload["sha"] = sha

        resp = requests.put(url, headers=headers, json=payload, timeout=25)
        if resp.status_code not in (200, 201):
            return False, f"Erro HTTP {resp.status_code} ao enviar para o GitHub: {resp.text[:200]}"

        new_sha = resp.json().get("content", {}).get("sha", "")
        if new_sha:
            st.session_state["github_db_sha"] = new_sha
        st.session_state["ultima_sync"] = now_br().strftime("%d/%m/%Y %H:%M:%S")
        return True, f"Sincronizado com `{cfg['repo']}` em {st.session_state['ultima_sync']}."
    except Exception as e:
        return False, f"Falha na sincronização (upload): {e}"


# ==============================================================================
# BANCO DE DADOS SQLITE + MIGRAÇÕES SEGURAS
# ==============================================================================
def get_conn():
    con = sqlite3.connect(get_db_path(), check_same_thread=False)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys = ON;")
    return con


def _table_columns(con, table_name):
    rows = con.execute(f"PRAGMA table_info({table_name})").fetchall()
    return {r[1] for r in rows}


def init_and_migrate_db():
    con = get_conn()
    cur = con.cursor()

    # 1. Notas de Corretagem
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS notas_corretagem (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            numero_nota TEXT NOT NULL,
            data_pregao TEXT NOT NULL,
            corretora TEXT DEFAULT '',
            taxas_totais REAL NOT NULL DEFAULT 0.0,
            irrf_total REAL NOT NULL DEFAULT 0.0,
            observacao TEXT DEFAULT '',
            criado_em TEXT
        )
        """
    )

    # 2. Operações
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS operacoes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            nota_id INTEGER,
            numero_nota TEXT DEFAULT '',
            data_operacao TEXT NOT NULL,
            corretora TEXT DEFAULT '',
            ticker TEXT NOT NULL,
            classe TEXT NOT NULL,
            tipo TEXT NOT NULL,
            quantidade INTEGER NOT NULL,
            preco_unitario REAL NOT NULL,
            valor_bruto REAL NOT NULL DEFAULT 0.0,
            taxas REAL NOT NULL DEFAULT 0.0,
            irrf_dedo_duro REAL NOT NULL DEFAULT 0.0,
            valor_liquido REAL NOT NULL DEFAULT 0.0,
            observacao TEXT DEFAULT '',
            criado_em TEXT
        )
        """
    )

    cols_ops = _table_columns(con, "operacoes")
    for col, cdef in [
        ("nota_id", "INTEGER"),
        ("numero_nota", "TEXT DEFAULT ''"),
        ("corretora", "TEXT DEFAULT ''"),
        ("data_operacao", "TEXT DEFAULT ''"),
        ("valor_bruto", "REAL NOT NULL DEFAULT 0.0"),
        ("taxas", "REAL NOT NULL DEFAULT 0.0"),
        ("irrf_dedo_duro", "REAL NOT NULL DEFAULT 0.0"),
        ("valor_liquido", "REAL NOT NULL DEFAULT 0.0"),
        ("observacao", "TEXT DEFAULT ''"),
        ("criado_em", "TEXT"),
    ]:
        if col not in cols_ops:
            cur.execute(f"ALTER TABLE operacoes ADD COLUMN {col} {cdef}")

    cols_ops = _table_columns(con, "operacoes")
    if "data" in cols_ops:
        cur.execute(
            "UPDATE operacoes SET data_operacao = data WHERE (data_operacao IS NULL OR data_operacao = '') AND data IS NOT NULL"
        )
    cur.execute(
        """
        UPDATE operacoes
        SET valor_bruto = COALESCE(quantidade, 0) * COALESCE(preco_unitario, 0)
        WHERE valor_bruto = 0 AND quantidade > 0 AND preco_unitario > 0
        """
    )
    cur.execute(
        """
        UPDATE operacoes
        SET valor_liquido = CASE
            WHEN UPPER(tipo) LIKE 'V%' THEN valor_bruto - COALESCE(taxas, 0) - COALESCE(irrf_dedo_duro, 0)
            ELSE valor_bruto + COALESCE(taxas, 0)
        END
        WHERE valor_liquido = 0 AND valor_bruto > 0
        """
    )

    # 3. Proventos
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS proventos (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ticker TEXT NOT NULL,
            classe TEXT NOT NULL,
            tipo_provento TEXT NOT NULL DEFAULT 'Dividendo',
            data_com TEXT NOT NULL,
            data_pagamento TEXT NOT NULL,
            qtd_na_data_com INTEGER NOT NULL DEFAULT 0,
            valor_por_cota REAL NOT NULL DEFAULT 0.0,
            valor_total REAL NOT NULL DEFAULT 0.0,
            observacao TEXT DEFAULT '',
            criado_em TEXT
        )
        """
    )

    cols_prov = _table_columns(con, "proventos")
    for col, cdef in [
        ("classe", "TEXT DEFAULT ''"),
        ("tipo_provento", "TEXT NOT NULL DEFAULT 'Dividendo'"),
        ("data_com", "TEXT DEFAULT ''"),
        ("data_pagamento", "TEXT DEFAULT ''"),
        ("qtd_na_data_com", "INTEGER NOT NULL DEFAULT 0"),
        ("valor_por_cota", "REAL NOT NULL DEFAULT 0.0"),
        ("valor_total", "REAL NOT NULL DEFAULT 0.0"),
        ("observacao", "TEXT DEFAULT ''"),
        ("criado_em", "TEXT"),
    ]:
        if col not in cols_prov:
            cur.execute(f"ALTER TABLE proventos ADD COLUMN {col} {cdef}")

    cols_prov = _table_columns(con, "proventos")
    if "tipo" in cols_prov:
        cur.execute(
            "UPDATE proventos SET tipo_provento = tipo WHERE (tipo_provento IS NULL OR tipo_provento = '' OR tipo_provento = 'Dividendo') AND tipo IS NOT NULL AND tipo != ''"
        )
    if "valor" in cols_prov:
        cur.execute(
            "UPDATE proventos SET valor_total = valor WHERE valor_total = 0 AND valor IS NOT NULL AND valor > 0"
        )
    if "valor_liquido" in cols_prov:
        cur.execute(
            "UPDATE proventos SET valor_total = valor_liquido WHERE valor_total = 0 AND valor_liquido IS NOT NULL AND valor_liquido > 0"
        )
    if "data" in cols_prov:
        cur.execute(
            "UPDATE proventos SET data_pagamento = data WHERE (data_pagamento IS NULL OR data_pagamento = '') AND data IS NOT NULL"
        )
    cur.execute(
        "UPDATE proventos SET data_com = data_pagamento WHERE (data_com IS NULL OR data_com = '') AND data_pagamento != ''"
    )

    # 4. Cadastro de Ativos & Watchlist Fundamentalista
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS ativos_cadastro (
            ticker TEXT PRIMARY KEY,
            classe TEXT NOT NULL,
            setor TEXT DEFAULT '',
            risco TEXT DEFAULT '',
            preco_teto REAL DEFAULT 0.0,
            vacancia_manual REAL,
            payout_manual REAL,
            cagr_receita_manual REAL,
            cagr_lucro_manual REAL,
            div_liq_ebitda_manual REAL,
            recorrencia TEXT DEFAULT '',
            em_watchlist INTEGER DEFAULT 0,
            notas TEXT DEFAULT '',
            atualizado_em TEXT
        )
        """
    )

    cur.execute(
        """
        INSERT OR IGNORE INTO ativos_cadastro (ticker, classe, atualizado_em)
        SELECT DISTINCT UPPER(TRIM(ticker)), COALESCE(NULLIF(TRIM(classe), ''), 'Renda Fixa / Outros'), ?
        FROM operacoes
        WHERE ticker IS NOT NULL AND TRIM(ticker) != ''
        """,
        (now_br().isoformat(timespec="seconds"),),
    )

    # 5. Cache de Indicadores Fundamentalistas
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS fundamentos_cache (
            ticker TEXT PRIMARY KEY,
            fonte TEXT DEFAULT '',
            cotacao REAL,
            dados_json TEXT DEFAULT '{}',
            atualizado_em TEXT
        )
        """
    )

    con.commit()
    con.close()


# ==============================================================================
# CÁLCULOS FINANCEIROS: RATEIO, POSIÇÃO, PREÇO MÉDIO & DATA COM
# ==============================================================================
def ratear_taxas_nota(itens, taxas_totais):
    """
    Rateia proporcionalmente ao volume financeiro bruto (qtd * preco_unitario).
    Ajusta eventual diferença de centavos no item de maior volume para garantir
    soma(taxa_rateada) == round(taxas_totais, 2).
    """
    taxas_totais = round(max(0.0, float(taxas_totais or 0.0)), 2)
    brutos = [int(it["quantidade"]) * float(it["preco_unitario"]) for it in itens]
    total_bruto = sum(brutos)

    resultados = []
    if not itens:
        return resultados

    if total_bruto <= 0 or taxas_totais == 0.0:
        taxas_ind = [0.0] * len(itens)
    else:
        taxas_ind = [round(taxas_totais * (b / total_bruto), 2) for b in brutos]
        diff = round(taxas_totais - sum(taxas_ind), 2)
        if abs(diff) > 0:
            idx_maior = int(np.argmax(brutos))
            taxas_ind[idx_maior] = round(max(0.0, taxas_ind[idx_maior] + diff), 2)

    for it, bruto, tx in zip(itens, brutos, taxas_ind):
        tipo = it["tipo"]
        qtd = int(it["quantidade"])
        preco = float(it["preco_unitario"])
        irrf = round(float(it.get("irrf_dedo_duro", 0.0) or 0.0), 2) if tipo == "Venda" else 0.0
        peso_pct = (bruto / total_bruto * 100.0) if total_bruto > 0 else 0.0

        if tipo == "Compra":
            val_liq = round(bruto + tx, 2)
            preco_efetivo = val_liq / qtd if qtd > 0 else preco
        else:
            val_liq = round(bruto - tx - irrf, 2)
            preco_efetivo = (bruto - tx) / qtd if qtd > 0 else preco

        resultados.append(
            {
                **it,
                "quantidade": qtd,
                "preco_unitario": preco,
                "valor_bruto": round(bruto, 2),
                "peso_pct": round(peso_pct, 2),
                "taxas": tx,
                "irrf_dedo_duro": irrf,
                "valor_liquido": val_liq,
                "preco_efetivo": round(preco_efetivo, 4),
            }
        )
    return resultados


def carregar_tabelas():
    con = get_conn()
    df_notas = pd.read_sql_query("SELECT * FROM notas_corretagem ORDER BY data_pregao DESC, id DESC", con)
    df_ops = pd.read_sql_query("SELECT * FROM operacoes ORDER BY data_operacao ASC, id ASC", con)
    df_prov = pd.read_sql_query("SELECT * FROM proventos ORDER BY data_com DESC, data_pagamento DESC, id DESC", con)
    df_cad = pd.read_sql_query("SELECT * FROM ativos_cadastro ORDER BY ticker ASC", con)
    df_cache = pd.read_sql_query("SELECT * FROM fundamentos_cache ORDER BY ticker ASC", con)
    con.close()

    if not df_ops.empty:
        df_ops["ticker"] = df_ops["ticker"].astype(str).str.upper().str.strip()
        df_ops["quantidade"] = pd.to_numeric(df_ops["quantidade"], errors="coerce").fillna(0).round().astype(int)
        for col in ("preco_unitario", "valor_bruto", "taxas", "irrf_dedo_duro", "valor_liquido"):
            df_ops[col] = pd.to_numeric(df_ops[col], errors="coerce").fillna(0.0)
        df_ops["tipo"] = df_ops["tipo"].apply(lambda x: "Venda" if str(x).strip().upper().startswith("V") else "Compra")

    if not df_prov.empty:
        df_prov["ticker"] = df_prov["ticker"].astype(str).str.upper().str.strip()
        df_prov["qtd_na_data_com"] = pd.to_numeric(df_prov["qtd_na_data_com"], errors="coerce").fillna(0).round().astype(int)
        for col in ("valor_por_cota", "valor_total"):
            df_prov[col] = pd.to_numeric(df_prov[col], errors="coerce").fillna(0.0)

    return df_notas, df_ops, df_prov, df_cad, df_cache


def calcular_quantidade_na_data(df_ops, ticker, data_limite_str):
    """
    Calcula a quantidade inteira do ticker no fechamento da data informada
    (data_operacao <= data_limite_str).
    """
    if df_ops.empty or not ticker:
        return 0
    t = norm_ticker(ticker)
    sub = df_ops[(df_ops["ticker"] == t) & (df_ops["data_operacao"].astype(str).str[:10] <= str(data_limite_str)[:10])]
    if sub.empty:
        return 0
    compras = int(sub.loc[sub["tipo"] == "Compra", "quantidade"].sum())
    vendas = int(sub.loc[sub["tipo"] == "Venda", "quantidade"].sum())
    return max(0, compras - vendas)


def calcular_carteira_e_vendas(df_ops, df_cad):
    """
    Calcula posição consolidada (PM ponderado com rateio de taxas) e histórico de vendas.
    O IRRF dedo-duro (0,005%) é mantido separado como imposto antecipado a compensar.
    """
    if df_ops.empty:
        return pd.DataFrame(), pd.DataFrame()

    mapa_classe = {}
    if not df_cad.empty:
        for _, r in df_cad.iterrows():
            mapa_classe[norm_ticker(r["ticker"])] = str(r["classe"])

    df_ord = df_ops.copy()
    df_ord["_ordem_tipo"] = df_ord["tipo"].apply(lambda t: 0 if t == "Compra" else 1)
    df_ord = df_ord.sort_values(["data_operacao", "_ordem_tipo", "id"])

    estado = {}
    vendas_realizadas = []

    for _, row in df_ord.iterrows():
        t = norm_ticker(row["ticker"])
        classe = mapa_classe.get(t) or str(row["classe"]) or sugerir_classe_ticker(t)
        qtd = int(row["quantidade"])
        preco = float(row["preco_unitario"])
        bruto = float(row["valor_bruto"]) if float(row["valor_bruto"]) > 0 else qtd * preco
        taxa = float(row["taxas"])
        irrf = float(row["irrf_dedo_duro"])

        if t not in estado:
            estado[t] = {
                "ticker": t,
                "classe": classe,
                "quantidade": 0,
                "custo_total": 0.0,
                "pm": 0.0,
                "taxas_compra_acum": 0.0,
                "irrf_acum": 0.0,
                "resultado_realizado": 0.0,
            }

        st_t = estado[t]
        st_t["classe"] = classe

        if row["tipo"] == "Compra":
            custo_op = bruto + taxa
            st_t["quantidade"] += qtd
            st_t["custo_total"] += custo_op
            st_t["taxas
