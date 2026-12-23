import base64
import hmac
import io
import math
import re
import sqlite3
import tempfile
import unicodedata
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd
import requests
import streamlit as st
import yfinance as yf

st.set_page_config(
    page_title="Sistema LSR B3 — Controle de Investimentos",
    page_icon="📈",
    layout="wide",
    initial_sidebar_state="collapsed",
)

# Remove barra lateral, menu, cabeçalho e rodapé do Streamlit
st.markdown(
    """
    <style>
        #MainMenu {visibility: hidden;}
        footer {visibility: hidden;}
        header {visibility: hidden;}
        [data-testid="stHeader"] {display: none;}
        [data-testid="stToolbar"] {display: none;}
        [data-testid="stDecoration"] {display: none;}
        [data-testid="stSidebar"] {display: none;}
        [data-testid="collapsedControl"] {display: none;}
        .block-container {
            padding-top: 1.5rem;
            padding-bottom: 2rem;
        }
    </style>
    """,
    unsafe_allow_html=True,
)

try:
    TZ_MS = ZoneInfo("America/Campo_Grande")
except Exception:
    TZ_MS = timezone(timedelta(hours=-4))

CLASSES_B3 = [
    "Ação",
    "FII",
    "ETF",
    "BDR",
    "FI-Infra",
    "Fiagro",
    "Unit",
    "Outro",
]

TIPOS_PROVENTO = [
    "Dividendo",
    "JCP",
    "Rendimento (FII/FI-Infra/Fiagro)",
    "Amortização",
    "Bonificação em dinheiro",
    "Aluguel / Reembolso",
    "Outro",
]

CATEGORIAS_FUND = {
    "dividendos": "Ações de Dividendos",
    "crescimento": "Ações de Crescimento",
    "fiis": "FIIs / Fiagros",
}

REQUIRED_SECRETS = (
    "GITHUB_TOKEN",
    "GITHUB_REPO",
    "GITHUB_BRANCH",
    "GITHUB_DB_PATH",
    "APP_PASSWORD",
)

BOLSAI_BASE_URL = "https://api.usebolsai.com/api/v1"
BCB_SELIC_URL = "https://api.bcb.gov.br/dados/serie/bcdata.sgs.432/dados/ultimos/1?formato=json"
FUNDAMENTUS_ACOES_URL = "https://www.fundamentus.com.br/resultado.php"
FUNDAMENTUS_FIIS_URL = "https://www.fundamentus.com.br/fii_resultado.php"
FUNDAMENTUS_FII_PROV_URL = "https://www.fundamentus.com.br/fii_proventos.php"
FUNDAMENTUS_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "pt-BR,pt;q=0.9,en-US;q=0.8,en;q=0.7",
}
DB_PATH = Path(tempfile.gettempdir()) / "controle_investimentos_b3.db"


def agora_ms() -> datetime:
    return datetime.now(TZ_MS)


def fmt_brl(valor: float, casas: int = 2) -> str:
    s = f"{float(valor):,.{casas}f}"
    return "R$ " + s.replace(",", "X").replace(".", ",").replace("X", ".")


def fmt_pct(valor: float | None, casas: int = 2, sinal: bool = False) -> str:
    if valor is None or pd.isna(valor):
        return "—"
    v = float(valor)
    prefixo = "+" if sinal and v > 0 else ""
    return f"{prefixo}{v:.{casas}f}%".replace(".", ",")


def fmt_num(valor: float | None, casas: int = 2) -> str:
    if valor is None or pd.isna(valor):
        return "—"
    return f"{float(valor):,.{casas}f}".replace(",", "X").replace(".", ",").replace("X", ".")


def fmt_qtd(valor: float) -> str:
    return f"{int(round(float(valor))):,}".replace(",", ".")


def fmt_mes(ym: str) -> str:
    partes = str(ym).split("-")
    if len(partes) == 2:
        return f"{partes[1]}/{partes[0]}"
    return str(ym)


def fmt_data_br(iso_str: str) -> str:
    if not iso_str:
        return "—"
    try:
        return datetime.strptime(str(iso_str)[:10], "%Y-%m-%d").strftime("%d/%m/%Y")
    except ValueError:
        return str(iso_str)


def normalizar_ticker(valor: str) -> str:
    return valor.strip().upper().replace(" ", "").replace(".SA", "")


def _normalizar_chave_col(texto: str) -> str:
    sem_acento = "".join(
        c for c in unicodedata.normalize("NFKD", str(texto)) if not unicodedata.combining(c)
    )
    return re.sub(r"[^a-z0-9]", "", sem_acento.lower())


def _achar_coluna(colunas: list[str], candidatos: list[str], substrings: list[tuple[str, ...]] = None) -> str | None:
    mapa = {_normalizar_chave_col(c): c for c in colunas}
    for cand in candidatos:
        chave = _normalizar_chave_col(cand)
        if chave in mapa:
            return mapa[chave]
    if substrings:
        for norm_c, orig_c in mapa.items():
            for grupo in substrings:
                if all(tok in norm_c for tok in grupo):
                    return orig_c
    return None


def validar_secrets() -> bool:
    faltando = [k for k in REQUIRED_SECRETS if k not in st.secrets or not str(st.secrets[k]).strip()]
    if faltando:
        st.error(
            "Configuração incompleta nos Secrets do Streamlit. "
            f"Chaves ausentes ou vazias: {', '.join(faltando)}"
        )
        return False
    return True


def tela_login() -> bool:
    if st.session_state.get("autenticado"):
        return True

    st.markdown(
        """
        <style>
            .login-spacer { height: 6vh; }
            .login-brand {
                display: flex;
                flex-direction: column;
                align-items: center;
                justify-content: center;
                text-align: center;
                padding: 1rem 0;
            }
        </style>
        <div class="login-spacer"></div>
        """,
        unsafe_allow_html=True,
    )

    _, col_logo, col_gap, col_form, _ = st.columns([0.8, 2.2, 0.4, 2.4, 0.8], vertical_alignment="center")

    with col_logo:
        logo_path = Path(__file__).parent / "logo_lsr_b3.png"
        if logo_path.exists():
            _, c_img, _ = st.columns([0.5, 3.0, 0.5])
            with c_img:
                st.image(str(logo_path), use_container_width=True)
        else:
            st.markdown(
                """
                <div class="login-brand">
                    <div style="width:180px;height:180px;border-radius:50%;
                                background:#0b1f3a;border:4px solid #d4af37;
                                display:flex;flex-direction:column;align-items:center;justify-content:center;
                                color:#f5d061;font-weight:700;font-size:28px;letter-spacing:2px;">
                        LSR
                        <span style="font-size:12px;color:#2ecc71;letter-spacing:1px;margin-top:4px;">B3</span>
                    </div>
                </div>
                """,
                unsafe_allow_html=True,
            )
        st.markdown(
            "<h3 style='text-align:center; margin-top:0.5rem; margin-bottom:0.1rem;'>Sistema LSR B3</h3>"
            "<p style='text-align:center; color:#8899a6; margin-top:0;'>Controle de Investimentos</p>",
            unsafe_allow_html=True,
        )

    with col_form:
        with st.container(border=True):
            st.markdown("### 🔐 Acesso Restrito")
            st.caption("Digite sua senha para acessar sua carteira e análises.")
            with st.form("form_login"):
                senha_digitada = st.text_input("Senha", type="password", placeholder="••••••••")
                entrar = st.form_submit_button("Entrar", type="primary", use_container_width=True)

            if entrar:
                senha_correta = str(st.secrets["APP_PASSWORD"])
                if hmac.compare_digest(senha_digitada, senha_correta):
                    st.session_state["autenticado"] = True
                    st.rerun()
                else:
                    st.error("Senha incorreta.")

    return False


# ---------------------------------------------------------------------------
# Banco de dados SQLite + Migração automática + GitHub Contents API
# ---------------------------------------------------------------------------

def _colunas_tabela(conn: sqlite3.Connection, tabela: str) -> set[str]:
    cur = conn.execute(f"PRAGMA table_info({tabela})")
    return {row[1] for row in cur.fetchall()}


def init_db(db_path: Path) -> None:
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS operacoes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                data_operacao TEXT NOT NULL,
                numero_nota TEXT DEFAULT '',
                ticker TEXT NOT NULL,
                classe TEXT NOT NULL,
                tipo_operacao TEXT NOT NULL,
                quantidade INTEGER NOT NULL,
                preco_unitario REAL NOT NULL,
                taxas REAL NOT NULL DEFAULT 0.0,
                irrf REAL NOT NULL DEFAULT 0.0,
                observacao TEXT DEFAULT '',
                criado_em TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS proventos (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                data_com TEXT DEFAULT '',
                data_pagamento TEXT NOT NULL,
                ticker TEXT NOT NULL,
                classe TEXT NOT NULL,
                tipo_provento TEXT NOT NULL,
                valor_por_cota REAL NOT NULL DEFAULT 0.0,
                qtd_data_com INTEGER NOT NULL DEFAULT 0,
                valor_liquido REAL NOT NULL,
                observacao TEXT DEFAULT '',
                criado_em TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS watchlist_fundamentalista (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ticker TEXT NOT NULL,
                categoria TEXT NOT NULL,
                criado_em TEXT NOT NULL,
                UNIQUE(ticker, categoria)
            )
            """
        )

        # Migração segura para bancos já existentes
        cols_op = _colunas_tabela(conn, "operacoes")
        if "numero_nota" not in cols_op:
            conn.execute("ALTER TABLE operacoes ADD COLUMN numero_nota TEXT DEFAULT ''")
        if "irrf" not in cols_op:
            conn.execute("ALTER TABLE operacoes ADD COLUMN irrf REAL NOT NULL DEFAULT 0.0")

        cols_prov = _colunas_tabela(conn, "proventos")
        if "data_com" not in cols_prov:
            conn.execute("ALTER TABLE proventos ADD COLUMN data_com TEXT DEFAULT ''")
        if "valor_por_cota" not in cols_prov:
            conn.execute("ALTER TABLE proventos ADD COLUMN valor_por_cota REAL NOT NULL DEFAULT 0.0")
        if "qtd_data_com" not in cols_prov:
            conn.execute("ALTER TABLE proventos ADD COLUMN qtd_data_com INTEGER NOT NULL DEFAULT 0")

        conn.commit()
    finally:
        conn.close()


def github_headers(raw: bool = False) -> dict:
    accept = "application/vnd.github.raw+json" if raw else "application/vnd.github+json"
    return {
        "Authorization": f"Bearer {str(st.secrets['GITHUB_TOKEN']).strip()}",
        "Accept": accept,
        "X-GitHub-Api-Version": "2026-03-10",
    }


def github_repo_url() -> str:
    repo = str(st.secrets["GITHUB_REPO"]).strip()
    return f"https://api.github.com/repos/{repo}"


def github_contents_url() -> str:
    path = str(st.secrets["GITHUB_DB_PATH"]).strip().lstrip("/")
    return f"{github_repo_url()}/contents/{path}"


def github_branch() -> str:
    return str(st.secrets["GITHUB_BRANCH"]).strip()


def verificar_acesso_repo() -> tuple[bool, str]:
    try:
        resp = requests.get(github_repo_url(), headers=github_headers(), timeout=20)
    except requests.RequestException as exc:
        return False, f"Falha de conexão com o GitHub: {exc}"

    if resp.status_code == 200:
        return True, "ok"
    if resp.status_code in (401, 403):
        return (
            False,
            f"Sem permissão no repositório (HTTP {resp.status_code}). "
            "Verifique o GITHUB_TOKEN e a permissão Contents (Read and write).",
        )
    if resp.status_code == 404:
        return False, "Repositório de dados não encontrado (HTTP 404). Confira GITHUB_REPO."
    return False, f"Erro ao consultar repositório (HTTP {resp.status_code})."


def obter_sha_remoto() -> tuple[bool, str | None, str]:
    try:
        resp = requests.get(
            github_contents_url(),
            headers=github_headers(),
            params={"ref": github_branch()},
            timeout=20,
        )
    except requests.RequestException as exc:
        return False, None, f"Falha de conexão com o GitHub: {exc}"

    if resp.status_code == 200:
        return True, resp.json().get("sha"), "ok"
    if resp.status_code == 404:
        repo_ok, repo_msg = verificar_acesso_repo()
        if not repo_ok:
            return False, None, repo_msg
        return True, None, "nao_existe"
    return False, None, f"Erro ao verificar banco no GitHub (HTTP {resp.status_code})."


def baixar_db_github(db_path: Path) -> tuple[bool, str]:
    try:
        resp = requests.get(
            github_contents_url(),
            headers=github_headers(),
            params={"ref": github_branch()},
            timeout=25,
        )
    except requests.RequestException as exc:
        return False, f"Falha de conexão ao baixar banco do GitHub: {exc}"

    if resp.status_code == 404:
        repo_ok, repo_msg = verificar_acesso_repo()
        if not repo_ok:
            return False, repo_msg
        init_db(db_path)
        st.session_state["github_db_sha"] = None
        st.session_state["ultimo_sync"] = agora_ms().strftime("%d/%m/%Y %H:%M:%S")
        return True, "Repositório conectado! O arquivo investimentos.db será criado no primeiro lançamento."

    if resp.status_code != 200:
        return False, f"Erro HTTP {resp.status_code} ao ler o GitHub: {resp.text[:200]}"

    data = resp.json()
    sha = data.get("sha")
    content_b64 = data.get("content", "")

    if content_b64:
        raw_bytes = base64.b64decode(content_b64)
    elif data.get("size", 0) > 0:
        try:
            resp_raw = requests.get(
                github_contents_url(),
                headers=github_headers(raw=True),
                params={"ref": github_branch()},
                timeout=30,
            )
            if resp_raw.status_code != 200:
                return False, f"Erro HTTP {resp_raw.status_code} ao baixar arquivo bruto."
            raw_bytes = resp_raw.content
        except requests.RequestException as exc:
            return False, f"Falha ao baixar arquivo bruto: {exc}"
    else:
        init_db(db_path)
        st.session_state["github_db_sha"] = sha
        st.session_state["ultimo_sync"] = agora_ms().strftime("%d/%m/%Y %H:%M:%S")
        return True, "Banco sincronizado."

    if raw_bytes and not raw_bytes.startswith(b"SQLite format 3\x00"):
        return False, "O arquivo baixado do GitHub não é um banco SQLite válido."

    tmp_path = db_path.with_suffix(".tmp")
    tmp_path.write_bytes(raw_bytes)
    tmp_path.replace(db_path)
    init_db(db_path)

    st.session_state["github_db_sha"] = sha
    st.session_state["ultimo_sync"] = agora_ms().strftime("%d/%m/%Y %H:%M:%S")
    return True, "Banco sincronizado com o GitHub."


def enviar_db_github(db_path: Path, mensagem_commit: str) -> tuple[bool, str]:
    raw_bytes = db_path.read_bytes()
    payload = {
        "message": mensagem_commit,
        "content": base64.b64encode(raw_bytes).decode("ascii"),
        "branch": github_branch(),
    }
    sha_atual = st.session_state.get("github_db_sha")
    if sha_atual:
        payload["sha"] = sha_atual

    try:
        resp = requests.put(
            github_contents_url(),
            headers=github_headers(),
            json=payload,
            timeout=30,
        )
    except requests.RequestException as exc:
        return False, f"Falha de conexão ao salvar no GitHub: {exc}"

    if resp.status_code in (200, 201):
        novo_sha = resp.json().get("content", {}).get("sha")
        st.session_state["github_db_sha"] = novo_sha
        st.session_state["ultimo_sync"] = agora_ms().strftime("%d/%m/%Y %H:%M:%S")
        return True, "Salvo e sincronizado com o GitHub!"

    if resp.status_code == 409:
        return (
            False,
            "Conflito de versão: o banco foi alterado em outro dispositivo. "
            "Vá na aba 'Configurações' e clique em 'Sincronizar do GitHub'.",
        )

    return False, f"Erro HTTP {resp.status_code} ao enviar para o GitHub: {resp.text[:250]}"


def executar_escrita(fn_db, mensagem_commit: str) -> tuple[bool, str]:
    ok_sha, sha_remoto, msg_sha = obter_sha_remoto()
    if not ok_sha:
        return False, msg_sha

    if sha_remoto != st.session_state.get("github_db_sha"):
        ok_dl, msg_dl = baixar_db_github(DB_PATH)
        if not ok_dl:
            return False, msg_dl

    backup_bytes = DB_PATH.read_bytes() if DB_PATH.exists() else None

    try:
        fn_db(DB_PATH)
    except ValueError as exc:
        if backup_bytes is not None:
            DB_PATH.write_bytes(backup_bytes)
        return False, str(exc)

    ok_up, msg_up = enviar_db_github(DB_PATH, mensagem_commit)
    if not ok_up:
        if backup_bytes is not None:
            DB_PATH.write_bytes(backup_bytes)
        return False, msg_up

    return True, msg_up


# ---------------------------------------------------------------------------
# Leituras, gravações e cálculos B3
# ---------------------------------------------------------------------------

def carregar_operacoes() -> pd.DataFrame:
    init_db(DB_PATH)
    conn = sqlite3.connect(DB_PATH)
    try:
        df = pd.read_sql_query(
            """
            SELECT id, data_operacao, numero_nota, ticker, classe, tipo_operacao,
                   quantidade, preco_unitario, taxas, irrf, observacao
            FROM operacoes
            ORDER BY data_operacao ASC, id ASC
            """,
            conn,
        )
    finally:
        conn.close()

    if not df.empty:
        df["numero_nota"] = df["numero_nota"].fillna("").astype(str)
        df["quantidade"] = pd.to_numeric(df["quantidade"], errors="coerce").fillna(0).round().astype(int)
        df["preco_unitario"] = pd.to_numeric(df["preco_unitario"], errors="coerce").fillna(0.0)
        df["taxas"] = pd.to_numeric(df["taxas"], errors="coerce").fillna(0.0)
        df["irrf"] = pd.to_numeric(df["irrf"], errors="coerce").fillna(0.0)
        df["mes"] = df["data_operacao"].astype(str).str.slice(0, 7)
    return df


def carregar_proventos() -> pd.DataFrame:
    init_db(DB_PATH)
    conn = sqlite3.connect(DB_PATH)
    try:
        df = pd.read_sql_query(
            """
            SELECT id, data_com, data_pagamento, ticker, classe, tipo_provento,
                   valor_por_cota, qtd_data_com, valor_liquido, observacao
            FROM proventos
            ORDER BY data_pagamento ASC, id ASC
            """,
            conn,
        )
    finally:
        conn.close()

    if not df.empty:
        df["data_com"] = df["data_com"].fillna("").astype(str)
        df["valor_por_cota"] = pd.to_numeric(df["valor_por_cota"], errors="coerce").fillna(0.0)
        df["qtd_data_com"] = pd.to_numeric(df["qtd_data_com"], errors="coerce").fillna(0).round().astype(int)
        df["valor_liquido"] = pd.to_numeric(df["valor_liquido"], errors="coerce").fillna(0.0)
        df["mes"] = df["data_pagamento"].astype(str).str.slice(0, 7)
    return df


def carregar_watchlist(categoria: str | None = None) -> pd.DataFrame:
    init_db(DB_PATH)
    conn = sqlite3.connect(DB_PATH)
    try:
        if categoria:
            df = pd.read_sql_query(
                "SELECT id, ticker, categoria FROM watchlist_fundamentalista WHERE categoria = ? ORDER BY ticker ASC",
                conn,
                params=(categoria,),
            )
        else:
            df = pd.read_sql_query(
                "SELECT id, ticker, categoria FROM watchlist_fundamentalista ORDER BY categoria ASC, ticker ASC",
                conn,
            )
    finally:
        conn.close()
    return df


def mapa_classes_existentes(df_ops: pd.DataFrame) -> dict[str, str]:
    if df_ops.empty:
        return {}
    return dict(zip(df_ops["ticker"].astype(str), df_ops["classe"].astype(str)))


def quantidade_na_data(df_ops: pd.DataFrame, ticker: str, data_iso: str) -> int:
    if df_ops.empty or not ticker:
        return 0
    sub = df_ops[(df_ops["ticker"] == ticker) & (df_ops["data_operacao"] <= data_iso)]
    if sub.empty:
        return 0
    compras = int(sub[sub["tipo_operacao"] == "Compra"]["quantidade"].sum())
    vendas = int(sub[sub["tipo_operacao"] == "Venda"]["quantidade"].sum())
    return max(compras - vendas, 0)


def ratear_taxas_itens(itens: list[dict], taxas_totais: float) -> list[dict]:
    """Rateia as taxas e emolumentos da nota proporcionalmente ao valor bruto de cada item."""
    if not itens:
        return []
    brutos = [int(i["quantidade"]) * float(i["preco_unitario"]) for i in itens]
    total_bruto = sum(brutos)
    resultado = []
    soma_alocada = 0.0

    for idx, (item, bruto) in enumerate(zip(itens, brutos)):
        if total_bruto > 0:
            if idx == len(itens) - 1:
                taxa_item = round(max(float(taxas_totais) - soma_alocada, 0.0), 4)
            else:
                taxa_item = round(float(taxas_totais) * (bruto / total_bruto), 4)
                soma_alocada += taxa_item
        else:
            taxa_item = 0.0

        irrf_item = float(item.get("irrf", 0.0)) if item["tipo_operacao"] == "Venda" else 0.0
        copia = dict(item)
        copia["valor_bruto"] = bruto
        copia["taxas_rateadas"] = taxa_item
        copia["irrf"] = irrf_item
        if copia["tipo_operacao"] == "Compra":
            copia["valor_liquido"] = bruto + taxa_item
            copia["custo_unit_efetivo"] = copia["valor_liquido"] / int(copia["quantidade"])
        else:
            copia["valor_liquido"] = bruto - taxa_item - irrf_item
            copia["custo_unit_efetivo"] = copia["valor_liquido"] / int(copia["quantidade"])
        resultado.append(copia)
    return resultado


def calcular_posicoes(df_ops: pd.DataFrame) -> pd.DataFrame:
    if df_ops.empty:
        return pd.DataFrame(
            columns=["ticker", "classe", "quantidade", "preco_medio", "custo_total"]
        )

    posicoes: dict[str, dict] = {}
    df_ord = df_ops.sort_values(["data_operacao", "id"], ascending=True)

    for row in df_ord.itertuples(index=False):
        ticker = str(row.ticker)
        pos = posicoes.setdefault(
            ticker,
            {"classe": str(row.classe), "quantidade": 0, "custo_total": 0.0, "preco_medio": 0.0},
        )
        qtd = int(row.quantidade)
        preco = float(row.preco_unitario)
        taxas = float(row.taxas)

        if row.tipo_operacao == "Compra":
            pos["quantidade"] += qtd
            pos["custo_total"] += (qtd * preco) + taxas
            pos["preco_medio"] = (
                pos["custo_total"] / pos["quantidade"] if pos["quantidade"] > 0 else 0.0
            )
            pos["classe"] = str(row.classe)
        else:
            qtd_venda = min(qtd, pos["quantidade"])
            custo_baixado = qtd_venda * pos["preco_medio"]
            pos["quantidade"] -= qtd_venda
            pos["custo_total"] = max(pos["custo_total"] - custo_baixado, 0.0)
            if pos["quantidade"] <= 0:
                pos["quantidade"] = 0
                pos["custo_total"] = 0.0
                pos["preco_medio"] = 0.0

    linhas = [
        {
            "ticker": ticker,
            "classe": dados["classe"],
            "quantidade": int(dados["quantidade"]),
            "preco_medio": dados["preco_medio"],
            "custo_total": dados["custo_total"],
        }
        for ticker, dados in posicoes.items()
        if dados["quantidade"] > 0
    ]
    if not linhas:
        return pd.DataFrame(
            columns=["ticker", "classe", "quantidade", "preco_medio", "custo_total"]
        )

    return pd.DataFrame(linhas).sort_values("custo_total", ascending=False).reset_index(drop=True)


def calcular_evolucao_mensal(df_ops: pd.DataFrame, df_prov: pd.DataFrame) -> pd.DataFrame:
    meses = set()
    if not df_ops.empty:
        meses.update(df_ops["mes"].astype(str).tolist())
    if not df_prov.empty:
        meses.update(df_prov["mes"].astype(str).tolist())

    if not meses:
        return pd.DataFrame()

    linhas = []
    for mes in sorted(meses):
        compras = 0.0
        vendas = 0.0
        irrf_total = 0.0
        if not df_ops.empty:
            sub_ops = df_ops[df_ops["mes"] == mes]
            sub_c = sub_ops[sub_ops["tipo_operacao"] == "Compra"]
            sub_v = sub_ops[sub_ops["tipo_operacao"] == "Venda"]
            if not sub_c.empty:
                compras = float((sub_c["quantidade"] * sub_c["preco_unitario"] + sub_c["taxas"]).sum())
            if not sub_v.empty:
                vendas = float(
                    (sub_v["quantidade"] * sub_v["preco_unitario"] - sub_v["taxas"] - sub_v["irrf"]).sum()
                )
                irrf_total = float(sub_v["irrf"].sum())

        dividendos = 0.0
        jcp = 0.0
        rendimentos = 0.0
        outros = 0.0
        total_prov = 0.0
        if not df_prov.empty:
            sub_p = df_prov[df_prov["mes"] == mes]
            if not sub_p.empty:
                total_prov = float(sub_p["valor_liquido"].sum())
                dividendos = float(sub_p[sub_p["tipo_provento"] == "Dividendo"]["valor_liquido"].sum())
                jcp = float(sub_p[sub_p["tipo_provento"] == "JCP"]["valor_liquido"].sum())
                rendimentos = float(
                    sub_p[sub_p["tipo_provento"] == "Rendimento (FII/FI-Infra/Fiagro)"]["valor_liquido"].sum()
                )
                outros = max(total_prov - dividendos - jcp - rendimentos, 0.0)

        linhas.append(
            {
                "mes_iso": mes,
                "Mês": fmt_mes(mes),
                "compras": compras,
                "vendas": vendas,
                "irrf": irrf_total,
                "aporte_liq": compras - vendas,
                "dividendos": dividendos,
                "jcp": jcp,
                "rendimentos": rendimentos,
                "outros": outros,
                "proventos_total": total_prov,
            }
        )

    return pd.DataFrame(linhas)


def inserir_nota_corretagem(
    db_path: Path,
    numero_nota: str,
    data_op: str,
    itens_rateados: list[dict],
    obs_nota: str,
) -> None:
    conn = sqlite3.connect(db_path)
    try:
        saldo_delta: dict[str, int] = {}
        for item in itens_rateados:
            t = item["ticker"]
            q = int(item["quantidade"])
            if item["tipo_operacao"] == "Compra":
                saldo_delta[t] = saldo_delta.get(t, 0) + q
            else:
                saldo_delta[t] = saldo_delta.get(t, 0) - q

        for ticker, delta in saldo_delta.items():
            if delta < 0:
                cur = conn.execute(
                    "SELECT tipo_operacao, quantidade FROM operacoes WHERE ticker = ? AND data_operacao <= ?",
                    (ticker, data_op),
                )
                saldo_atual = 0
                for t_row, q_row in cur.fetchall():
                    saldo_atual += int(round(float(q_row))) if t_row == "Compra" else -int(round(float(q_row)))
                if saldo_atual + delta < 0:
                    raise ValueError(
                        f"Saldo insuficiente para vender {abs(delta)} de {ticker} em {fmt_data_br(data_op)} "
                        f"(disponível até essa data: {max(saldo_atual, 0)})."
                    )

        ts = agora_ms().isoformat(timespec="seconds")
        for item in itens_rateados:
            obs_final = item.get("observacao", "").strip() or obs_nota.strip()
            conn.execute(
                """
                INSERT INTO operacoes (
                    data_operacao, numero_nota, ticker, classe, tipo_operacao,
                    quantidade, preco_unitario, taxas, irrf, observacao, criado_em
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    data_op,
                    numero_nota.strip(),
                    item["ticker"],
                    item["classe"],
                    item["tipo_operacao"],
                    int(item["quantidade"]),
                    float(item["preco_unitario"]),
                    float(item["taxas_rateadas"]),
                    float(item["irrf"]),
                    obs_final,
                    ts,
                ),
            )
        conn.commit()
    finally:
        conn.close()


def excluir_operacao(db_path: Path, op_id: int) -> None:
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("DELETE FROM operacoes WHERE id = ?", (int(op_id),))
        conn.commit()
    finally:
        conn.close()


def excluir_nota(db_path: Path, numero_nota: str) -> None:
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("DELETE FROM operacoes WHERE numero_nota = ?", (numero_nota,))
        conn.commit()
    finally:
        conn.close()


def inserir_provento(
    db_path: Path,
    data_com: str,
    data_pg: str,
    ticker: str,
    classe: str,
    tipo_prov: str,
    valor_por_cota: float,
    qtd_data_com: int,
    valor_liq: float,
    obs: str,
) -> None:
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            """
            INSERT INTO proventos (
                data_com, data_pagamento, ticker, classe, tipo_provento,
                valor_por_cota, qtd_data_com, valor_liquido, observacao, criado_em
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                data_com,
                data_pg,
                ticker,
                classe,
                tipo_prov,
                float(valor_por_cota),
                int(qtd_data_com),
                float(valor_liq),
                obs.strip(),
                agora_ms().isoformat(timespec="seconds"),
            ),
        )
        conn.commit()
    finally:
        conn.close()


def excluir_provento(db_path: Path, prov_id: int) -> None:
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("DELETE FROM proventos WHERE id = ?", (int(prov_id),))
        conn.commit()
    finally:
        conn.close()


def adicionar_watchlist(db_path: Path, tickers: list[str], categoria: str) -> None:
    conn = sqlite3.connect(db_path)
    try:
        ts = agora_ms().isoformat(timespec="seconds")
        for t in tickers:
            conn.execute(
                """
                INSERT OR IGNORE INTO watchlist_fundamentalista (ticker, categoria, criado_em)
                VALUES (?, ?, ?)
                """,
                (t, categoria, ts),
            )
        conn.commit()
    finally:
        conn.close()


def remover_watchlist(db_path: Path, item_id: int) -> None:
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("DELETE FROM watchlist_fundamentalista WHERE id = ?", (int(item_id),))
        conn.commit()
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Taxa Selic automática via Banco Central (SGS 432)
# ---------------------------------------------------------------------------

@st.cache_data(ttl=86400, show_spinner=False)
def buscar_selic_bcb() -> tuple[float | None, str]:
    try:
        resp = requests.get(BCB_SELIC_URL, timeout=10)
        if resp.status_code == 200:
            dados = resp.json()
            if isinstance(dados, list) and dados:
                item = dados[0]
                valor = float(str(item.get("valor", "")).replace(",", "."))
                data_ref = str(item.get("data", ""))
                return valor, data_ref
    except (requests.RequestException, ValueError, TypeError):
        pass
    return None, ""


# ---------------------------------------------------------------------------
# Helpers numéricos + Fonte 1: Fundamentus (em lote, sem chave e sem cota)
# ---------------------------------------------------------------------------

def _parse_num_br(valor) -> float | None:
    if valor is None or (isinstance(valor, float) and pd.isna(valor)):
        return None
    if isinstance(valor, (int, float)):
        return float(valor)
    s = str(valor).strip()
    if s in ("", "-", "—", "N/A", "None", "nan"):
        return None
    s = s.replace("%", "").replace("R$", "").replace(" ", "")
    if "," in s and "." in s:
        s = s.replace(".", "").replace(",", ".")
    elif "," in s:
        s = s.replace(",", ".")
    try:
        return float(s)
    except ValueError:
        return None


@st.cache_data(ttl=43200, show_spinner=False)
def carregar_fundamentus_acoes() -> dict[str, dict]:
    """Lê a tabela completa de ações do Fundamentus em uma única requisição HTTP."""
    try:
        resp = requests.get(FUNDAMENTUS_ACOES_URL, headers=FUNDAMENTUS_HEADERS, timeout=20)
        if resp.status_code != 200:
            return {}
        if not resp.encoding or resp.encoding.lower() in ("ascii", "iso-8859-1"):
            resp.encoding = resp.apparent_encoding or "iso-8859-1"
        tabelas = pd.read_html(io.StringIO(resp.text), decimal=",", thousands=".")
        if not tabelas:
            return {}
        df = tabelas[0].copy()
        cols = [str(c).strip() for c in df.columns]
        df.columns = cols

        col_papel = _achar_coluna(cols, ["Papel"], [("papel",)])
        if not col_papel:
            return {}

        col_preco = _achar_coluna(cols, ["Cotação", "Cotacao"], [("cota",)])
        col_pl = _achar_coluna(cols, ["P/L"])
        col_pvp = _achar_coluna(cols, ["P/VP"])
        col_dy = _achar_coluna(cols, ["Div.Yield", "Div Yield"], [("div", "yield")])
        col_roe = _achar_coluna(cols, ["ROE"])
        col_ml = _achar_coluna(cols, ["Mrg. Líq.", "Mrg Líq.", "Mrg.Liq."], [("mrg", "liq")])
        col_ev = _achar_coluna(cols, ["EV/EBITDA"])
        col_dpl = _achar_coluna(
            cols,
            [
                "Dív.Brut/ Patrim.",
                "Div.Brut/ Patrim.",
                "Dív.Líq/ Patrim.",
                "Div.Liq/ Patrim.",
                "Dív.Brut/Patrim.",
                "Dív.Líq/Patrim.",
                "Dív.Bruta/ Patrim.",
            ],
            [("div", "patrim"), ("patrim",), ("div", "brut"), ("div", "pl")],
        )
        col_cresc = _achar_coluna(
            cols,
            ["Cresc. Rec.5a", "Cresc. Rec. 5a", "Cresc.Rec.5a"],
            [("cresc", "rec")],
        )

        resultado: dict[str, dict] = {}
        for _, r in df.iterrows():
            tk = normalizar_ticker(str(r.get(col_papel, "")))
            if not tk:
                continue
            resultado[tk] = {
                "Preço": _parse_num_br(r.get(col_preco)) if col_preco else None,
                "P/L": _parse_num_br(r.get(col_pl)) if col_pl else None,
                "P/VP": _parse_num_br(r.get(col_pvp)) if col_pvp else None,
                "DY 12m": _parse_num_br(r.get(col_dy)) if col_dy else None,
                "ROE": _parse_num_br(r.get(col_roe)) if col_roe else None,
                "Margem Líq.": _parse_num_br(r.get(col_ml)) if col_ml else None,
                "EV/EBITDA": _parse_num_br(r.get(col_ev)) if col_ev else None,
                "Dív./PL": _parse_num_br(r.get(col_dpl)) if col_dpl else None,
                "Cresc. Receita": _parse_num_br(r.get(col_cresc)) if col_cresc else None,
            }
        return resultado
    except Exception:
        return {}


@st.cache_data(ttl=43200, show_spinner=False)
def carregar_fundamentus_fiis() -> dict[str, dict]:
    """Lê a tabela completa de FIIs do Fundamentus em uma única requisição HTTP."""
    try:
        resp = requests.get(FUNDAMENTUS_FIIS_URL, headers=FUNDAMENTUS_HEADERS, timeout=20)
        if resp.status_code != 200:
            return {}
        if not resp.encoding or resp.encoding.lower() in ("ascii", "iso-8859-1"):
            resp.encoding = resp.apparent_encoding or "iso-8859-1"
        tabelas = pd.read_html(io.StringIO(resp.text), decimal=",", thousands=".")
        if not tabelas:
            return {}
        df = tabelas[0].copy()
        cols = [str(c).strip() for c in df.columns]
        df.columns = cols

        col_papel = _achar_coluna(cols, ["Papel"], [("papel",)])
        if not col_papel:
            return {}
        col_preco = _achar_coluna(cols, ["Cotação", "Cotacao"], [("cota",)])
        col_dy = _achar_coluna(cols, ["Dividend Yield", "Div.Yield"], [("yield",)])
        col_pvp = _achar_coluna(cols, ["P/VP"])
        col_seg = _achar_coluna(cols, ["Segmento"], [("segment",)])

        resultado: dict[str, dict] = {}
        for _, r in df.iterrows():
            tk = normalizar_ticker(str(r.get(col_papel, "")))
            if not tk:
                continue
            seg = str(r.get(col_seg, "")).strip() if col_seg else ""
            resultado[tk] = {
                "Preço": _parse_num_br(r.get(col_preco)) if col_preco else None,
                "DY 12m": _parse_num_br(r.get(col_dy)) if col_dy else None,
                "P/VP": _parse_num_br(r.get(col_pvp)) if col_pvp else None,
                "Setor": seg if seg and seg not in ("nan", "None", "-") else "—",
            }
        return resultado
    except Exception:
        return {}


@st.cache_data(ttl=43200, show_spinner=False)
def buscar_ultimo_provento_fii_fundamentus(ticker: str) -> float | None:
    """Busca o último rendimento distribuído de um FII no Fundamentus."""
    try:
        resp = requests.get(
            FUNDAMENTUS_FII_PROV_URL,
            params={"papel": normalizar_ticker(ticker), "tipo": "2"},
            headers=FUNDAMENTUS_HEADERS,
            timeout=15,
        )
        if resp.status_code != 200:
            return None
        tabelas = pd.read_html(io.StringIO(resp.text), decimal=",", thousands=".")
        if not tabelas or tabelas[0].empty:
            return None
        df = tabelas[0].copy()
        df.columns = [str(c).strip() for c in df.columns]
        if "Valor" in df.columns:
            return _parse_num_br(df["Valor"].iloc[0])
        return None
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Fonte 2: bolsai (opcional) + Fonte 3: yfinance (último recurso)
# ---------------------------------------------------------------------------

def _pct_yahoo(valor) -> float | None:
    if valor is None:
        return None
    try:
        return float(valor) * 100.0
    except (TypeError, ValueError):
        return None


def _bolsai_key() -> str:
    try:
        return str(st.secrets.get("BOLSAI_API_KEY", "")).strip()
    except Exception:
        return ""


def _desempacotar_bolsai(payload) -> dict | None:
    if isinstance(payload, list):
        payload = payload[0] if payload and isinstance(payload[0], dict) else None
    if not isinstance(payload, dict):
        return None

    atual = payload
    for chave in ("data", "result", "results", "item", "fii", "fundamentals", "fundamental", "quote", "stock"):
        interno = atual.get(chave)
        if isinstance(interno, dict) and interno:
            mesclado = dict(atual)
            mesclado.pop(chave, None)
            mesclado.update(interno)
            atual = mesclado
        elif isinstance(interno, list) and interno and isinstance(interno[0], dict):
            mesclado = dict(atual)
            mesclado.pop(chave, None)
            mesclado.update(interno[0])
            atual = mesclado

    for chave in ("fundamentals", "indicators", "indicadores", "metrics", "valuation", "quote", "price_data"):
        interno = atual.get(chave)
        if isinstance(interno, dict) and interno:
            for k, v in interno.items():
                if k not in atual or atual[k] in (None, ""):
                    atual[k] = v

    return atual


def _primeiro_num(d: dict, *chaves) -> float | None:
    for k in chaves:
        v = d.get(k)
        if v is not None and v != "":
            num = _parse_num_br(v)
            if num is not None:
                return num
    return None


def _primeiro_txt(d: dict, *chaves) -> str | None:
    for k in chaves:
        v = d.get(k)
        if v is not None and str(v).strip() not in ("", "None"):
            return str(v).strip()
    return None


def _bolsai_get_raw(endpoint: str) -> tuple[dict | list | None, int | None, str | None]:
    api_key = _bolsai_key()
    if not api_key:
        return None, None, None
    try:
        resp = requests.get(
            f"{BOLSAI_BASE_URL}{endpoint}",
            headers={"X-API-Key": api_key, "Accept": "application/json"},
            timeout=15,
        )
        rem = resp.headers.get("X-RateLimit-Remaining")
        if rem is not None:
            st.session_state["bolsai_remaining"] = rem
        if resp.status_code == 200:
            return resp.json(), 200, rem
        return None, resp.status_code, rem
    except requests.RequestException:
        return None, None, None


def _bolsai_get(endpoint: str) -> tuple[dict | None, int | None]:
    payload, status_code, _ = _bolsai_get_raw(endpoint)
    if payload is None:
        return None, status_code
    return _desempacotar_bolsai(payload), status_code


def _campos_essenciais_faltando(dados: dict, categoria: str) -> bool:
    if dados["Preço"] is None or dados["P/VP"] is None or dados["DY 12m"] is None:
        return True
    if categoria == "fiis":
        return dados["Últ. Prov."] is None
    if categoria == "dividendos":
        return any(dados[k] is None for k in ("P/L", "ROE", "Margem Líq.", "Dív./PL"))
    return any(dados[k] is None for k in ("P/L", "ROE", "Margem Líq.", "Cresc. Receita", "EV/EBITDA"))


@st.cache_data(ttl=43200, show_spinner=False)
def buscar_dados_fundamentalistas(ticker: str, categoria: str) -> dict:
    tk_norm = normalizar_ticker(ticker)
    dados = {
        "Ticker": tk_norm,
        "Preço": None,
        "DY 12m": None,
        "P/L": None,
        "P/VP": None,
        "ROE": None,
        "Margem Líq.": None,
        "Cresc. Receita": None,
        "EV/EBITDA": None,
        "Dív./PL": None,
        "Últ. Prov.": None,
        "Mín 52s": None,
        "Máx 52s": None,
        "Setor": "—",
        "Fonte": "—",
        "Status": "OK",
    }

    fontes = []

    # 1) Fonte principal: Fundamentus (1 requisição em lote, sem chave e sem limite de cota)
    if categoria == "fiis":
        mapa_fiis = carregar_fundamentus_fiis()
        item = mapa_fiis.get(tk_norm)
        if item:
            for k in ("Preço", "DY 12m", "P/VP"):
                if item.get(k) is not None:
                    dados[k] = item[k]
            if item.get("Setor") and item["Setor"] != "—":
                dados["Setor"] = item["Setor"]
            ult = buscar_ultimo_provento_fii_fundamentus(tk_norm)
            if ult is not None:
                dados["Últ. Prov."] = ult
            fontes.append("fundamentus")
    else:
        mapa_acoes = carregar_fundamentus_acoes()
        item = mapa_acoes.get(tk_norm)
        if item:
            for k in ("Preço", "P/L", "P/VP", "DY 12m", "ROE", "Margem Líq.", "EV/EBITDA", "Dív./PL", "Cresc. Receita"):
                if item.get(k) is not None:
                    dados[k] = item[k]
            fontes.append("fundamentus")

    # 2) Fallback 1: bolsai (apenas se faltar algum campo essencial)
    if _campos_essenciais_faltando(dados, categoria) and _bolsai_key():
        if categoria == "fiis":
            fii_data, st_fii = _bolsai_get(f"/fiis/{tk_norm}")
            if fii_data:
                usou_b = False
                if dados["Preço"] is None:
                    p = _primeiro_num(fii_data, "close_price", "price", "close", "cotacao", "preco")
                    if p is not None:
                        dados["Preço"] = p
                        usou_b = True
                if dados["DY 12m"] is None:
                    dy = _primeiro_num(fii_data, "dividend_yield_ttm", "dy_12m", "dividend_yield", "dy", "dividend_yield_12m")
                    if dy is not None:
                        dados["DY 12m"] = dy * 100.0 if 0 < dy < 1.0 else dy
                        usou_b = True
                if dados["P/VP"] is None:
                    pvp = _primeiro_num(fii_data, "pvp", "p_vp", "price_to_book", "p_vpa")
                    if pvp is not None:
                        dados["P/VP"] = pvp
                        usou_b = True
                if dados["Últ. Prov."] is None:
                    up = _primeiro_num(fii_data, "last_dividend", "ultimo_rendimento", "last_distribution", "last_provento")
                    if up is not None:
                        dados["Últ. Prov."] = up
                        usou_b = True
                if dados["Mín 52s"] is None:
                    dados["Mín 52s"] = _primeiro_num(fii_data, "low_52w", "min_52w", "fifty_two_week_low")
                if dados["Máx 52s"] is None:
                    dados["Máx 52s"] = _primeiro_num(fii_data, "high_52w", "max_52w", "fifty_two_week_high")
                if dados["Setor"] == "—":
                    seg = _primeiro_txt(fii_data, "segment", "segmento", "sector", "setor")
                    if seg:
                        dados["Setor"] = seg
                if usou_b:
                    fontes.append("bolsai")
            elif st_fii == 429:
                dados["Status"] = "Cota bolsai (429)"
        else:
            fund_data, st_fund = _bolsai_get(f"/fundamentals/{tk_norm}")
            if fund_data:
                usou_b = False
                if dados["Preço"] is None:
                    p = _primeiro_num(fund_data, "close_price", "price", "close", "cotacao", "preco")
                    if p is not None:
                        dados["Preço"] = p
                        usou_b = True
                if dados["P/L"] is None:
                    pl = _primeiro_num(fund_data, "pl", "p_l", "pe_ratio", "trailing_pe", "pe")
                    if pl is not None:
                        dados["P/L"] = pl
                        usou_b = True
                if dados["P/VP"] is None:
                    pvp = _primeiro_num(fund_data, "pvp", "p_vp", "pb_ratio", "price_to_book")
                    if pvp is not None:
                        dados["P/VP"] = pvp
                        usou_b = True
                if dados["DY 12m"] is None:
                    dy = _primeiro_num(fund_data, "dividend_yield", "dy", "dy_12m", "dividend_yield_ttm")
                    if dy is not None:
                        dados["DY 12m"] = dy * 100.0 if 0 < dy < 1.0 else dy
                        usou_b = True
                if dados["ROE"] is None:
                    roe = _primeiro_num(fund_data, "roe", "return_on_equity")
                    if roe is not None:
                        dados["ROE"] = roe * 100.0 if -1.0 < roe < 1.0 else roe
                        usou_b = True
                if dados["Margem Líq."] is None:
                    ml = _primeiro_num(fund_data, "margem_liquida", "net_margin", "profit_margin", "profit_margins")
                    if ml is not None:
                        dados["Margem Líq."] = ml * 100.0 if -1.0 < ml < 1.0 else ml
                        usou_b = True
                if dados["Cresc. Receita"] is None:
                    cr = _primeiro_num(fund_data, "crescimento_receita", "revenue_growth", "cagr_receita")
                    if cr is not None:
                        dados["Cresc. Receita"] = cr * 100.0 if -1.0 < cr < 1.0 else cr
                        usou_b = True
                if dados["EV/EBITDA"] is None:
                    ev = _primeiro_num(fund_data, "ev_ebitda", "ev_to_ebitda")
                    if ev is not None:
                        dados["EV/EBITDA"] = ev
                        usou_b = True
                if dados["Dív./PL"] is None:
                    dpl = _primeiro_num(fund_data, "divida_liquida_pl", "net_debt_equity", "debt_to_equity", "div_liquida_pl")
                    if dpl is not None:
                        dados["Dív./PL"] = dpl
                        usou_b = True
                if dados["Setor"] == "—":
                    seg = _primeiro_txt(fund_data, "sector", "setor", "segment", "industry")
                    if seg:
                        dados["Setor"] = seg
                if usou_b:
                    fontes.append("bolsai")
            elif st_fund == 429:
                dados["Status"] = "Cota bolsai (429)"

    # 3) Fallback 2: yfinance (apenas último recurso se ainda faltar campo essencial)
    if _campos_essenciais_faltando(dados, categoria):
        try:
            tk = yf.Ticker(f"{tk_norm}.SA")
            info = tk.info or {}
            usou_yf = False

            if dados["Preço"] is None:
                p = info.get("currentPrice") or info.get("regularMarketPrice") or info.get("previousClose")
                if p is not None:
                    dados["Preço"] = float(p)
                    usou_yf = True
            if dados["DY 12m"] is None and info.get("dividendYield") is not None:
                dy_f = float(info["dividendYield"])
                dados["DY 12m"] = dy_f if dy_f > 1.5 else dy_f * 100.0
                usou_yf = True
            if dados["P/L"] is None and info.get("trailingPE") is not None:
                dados["P/L"] = float(info["trailingPE"])
                usou_yf = True
            if dados["P/VP"] is None and info.get("priceToBook") is not None:
                dados["P/VP"] = float(info["priceToBook"])
                usou_yf = True
            if dados["ROE"] is None and info.get("returnOnEquity") is not None:
                dados["ROE"] = _pct_yahoo(info.get("returnOnEquity"))
                usou_yf = True
            if dados["Margem Líq."] is None and info.get("profitMargins") is not None:
                dados["Margem Líq."] = _pct_yahoo(info.get("profitMargins"))
                usou_yf = True
            if dados["Cresc. Receita"] is None and info.get("revenueGrowth") is not None:
                dados["Cresc. Receita"] = _pct_yahoo(info.get("revenueGrowth"))
                usou_yf = True
            if dados["EV/EBITDA"] is None and info.get("enterpriseToEbitda") is not None:
                dados["EV/EBITDA"] = float(info["enterpriseToEbitda"])
                usou_yf = True
            if dados["Dív./PL"] is None and info.get("debtToEquity") is not None:
                d_pl = float(info["debtToEquity"])
                dados["Dív./PL"] = d_pl / 100.0 if abs(d_pl) > 10 else d_pl
                usou_yf = True
            if dados["Mín 52s"] is None and info.get("fiftyTwoWeekLow") is not None:
                dados["Mín 52s"] = float(info["fiftyTwoWeekLow"])
                usou_yf = True
            if dados["Máx 52s"] is None and info.get("fiftyTwoWeekHigh") is not None:
                dados["Máx 52s"] = float(info["fiftyTwoWeekHigh"])
                usou_yf = True
            if dados["Setor"] == "—":
                setor_yf = info.get("sector") or info.get("industry")
                if setor_yf:
                    dados["Setor"] = setor_yf

            if usou_yf:
                fontes.append("yfinance")
        except Exception:
            if not fontes:
                dados["Status"] = "Erro na consulta"

    dados["Fonte"] = " + ".join(fontes) if fontes else "—"
    if dados["Preço"] is None and dados["Status"] == "OK":
        dados["Status"] = "Sem cotação"
    return dados


def avaliar_ativo(row: dict, categoria: str, ipca_ref: float, selic_ref: float) -> dict:
    """Calcula o Prêmio de Risco específico, Preço Teto Barsi (Dividendos) e a classificação."""
    preco = row.get("Preço")
    dy = row.get("DY 12m")
    pl = row.get("P/L")
    pvp = row.get("P/VP")
    roe = row.get("ROE")
    ml = row.get("Margem Líq.")
    cresc = row.get("Cresc. Receita")
    ev_ebitda = row.get("EV/EBITDA")
    div_pl = row.get("Dív./PL")
    ult_prov = row.get("Últ. Prov.")

    ey = (100.0 / pl) if (pl is not None and pl > 0) else None
    dpa_12m = None
    preco_teto = None
    margem_seg = None

    falhas: list[str] = []
    faltantes: list[str] = []
    eliminatorio = False

    def checar(nome: str, valor, condicao_ok, critico: bool = False):
        nonlocal eliminatorio
        if valor is None or pd.isna(valor):
            faltantes.append(nome)
            return
        if not condicao_ok(float(valor)):
            falhas.append(nome)
            if critico:
                eliminatorio = True

    if categoria == "dividendos":
        premio_ipca = (dy - ipca_ref) if dy is not None else None
        premio_selic = None

        if preco is not None and dy is not None and preco > 0 and dy >= 0:
            dpa_12m = float(preco) * (float(dy) / 100.0)
            preco_teto = dpa_12m / 0.06
            margem_seg = ((preco_teto - float(preco)) / float(preco)) * 100.0

        checar("DY<6%", dy, lambda v: v >= 6.0)
        checar("P/L", pl, lambda v: 0 < v <= 15.0)
        if pl is not None and not pd.isna(pl) and float(pl) <= 0:
            eliminatorio = True
        checar("P/VP>2", pvp, lambda v: v <= 2.0)
        checar("ROE<10%", roe, lambda v: v >= 10.0)
        checar("Margem<=0", ml, lambda v: v > 0.0, critico=True)
        checar("Dív/PL>1,5", div_pl, lambda v: v <= 1.5)
        checar("Prêmio IPCA+<=0", premio_ipca, lambda v: v > 0.0)

    elif categoria == "crescimento":
        premio_ipca = None
        premio_selic = (ey - selic_ref) if ey is not None else None

        checar("Cresc<10%", cresc, lambda v: v >= 10.0)
        checar("ROE<15%", roe, lambda v: v >= 15.0)
        checar("Margem<=0", ml, lambda v: v > 0.0, critico=True)
        checar("P/L", pl, lambda v: 0 < v <= 25.0)
        if pl is not None and not pd.isna(pl) and float(pl) <= 0:
            eliminatorio = True
        checar("EV/EBITDA>15", ev_ebitda, lambda v: v <= 15.0)
        checar("Prêmio EY Selic<0", premio_selic, lambda v: v >= 0.0)

    else:  # fiis
        premio_ipca = (dy - ipca_ref) if dy is not None else None
        premio_selic = None

        checar("P/VP (0,80–1,05)", pvp, lambda v: 0.80 <= v <= 1.05)
        if pvp is not None and not pd.isna(pvp) and float(pvp) > 1.20:
            eliminatorio = True
        checar("DY<8%", dy, lambda v: v >= 8.0)
        checar("Prêmio IPCA+<2%", premio_ipca, lambda v: v >= 2.0)
        checar("Últ. Prov.<=0", ult_prov, lambda v: v > 0.0, critico=True)

    if eliminatorio or len(falhas) >= 2:
        avaliacao = "❌ Inapto"
    elif len(falhas) == 1 or len(faltantes) >= 1:
        avaliacao = "⚠️ Atenção"
    else:
        avaliacao = "✅ Apto"

    partes = []
    if falhas:
        partes.append("Falha: " + ", ".join(falhas))
    if faltantes:
        partes.append("Sem dado: " + ", ".join(faltantes))
    motivo = " | ".join(partes) if partes else "Todos os critérios OK"

    return {
        "EY": ey,
        "DPA 12m": dpa_12m,
        "Preço Teto": preco_teto,
        "Margem Seg.": margem_seg,
        "Prêmio IPCA+": premio_ipca,
        "Prêmio Selic": premio_selic,
        "Avaliação": avaliacao,
        "Motivo": motivo,
    }


def coletar_avaliados_categoria(categoria: str, ipca_ref: float, selic_ref: float) -> pd.DataFrame:
    df_wl = carregar_watchlist(categoria)
    if df_wl.empty:
        return pd.DataFrame()
    resultados = []
    for t in df_wl["ticker"].tolist():
        d = buscar_dados_fundamentalistas(t, categoria)
        av = avaliar_ativo(d, categoria, ipca_ref, selic_ref)
        resultados.append({**d, **av})
    return pd.DataFrame(resultados)


def render_subaba_fundamentalista(
    categoria: str,
    titulo: str,
    df_ops: pd.DataFrame,
    ipca_ref: float,
    selic_ref: float,
) -> None:
    st.markdown(f"#### {titulo}")
    df_wl = carregar_watchlist(categoria)

    col_add, col_imp, col_upd = st.columns([2, 1.4, 1.1])
    with col_add:
        with st.form(f"form_wl_{categoria}", clear_on_submit=True):
            c_in, c_btn = st.columns([2.2, 1])
            novo_ticker = c_in.text_input(
                "Adicionar ticker",
                placeholder="Ex.: BBAS3, WEGE3, KNSC11",
                label_visibility="collapsed",
                key=f"in_wl_{categoria}",
            )
            add_btn = c_btn.form_submit_button("➕ Adicionar", width="stretch")

        if add_btn:
            t_limpo = normalizar_ticker(novo_ticker)
            if not t_limpo:
                st.error("Informe um ticker.")
            else:
                with st.spinner("Salvando na watchlist..."):
                    ok, msg = executar_escrita(
                        lambda p: adicionar_watchlist(p, [t_limpo], categoria),
                        f"Add watchlist {categoria}: {t_limpo}",
                    )
                if ok:
                    st.session_state["flash_msg"] = ("success", f"{t_limpo} adicionado em {titulo}.")
                    st.rerun()
                else:
                    st.error(msg)

    with col_imp:
        if st.button("📥 Importar da carteira", key=f"imp_{categoria}", width="stretch"):
            if df_ops.empty:
                st.warning("Não há ativos cadastrados nas operações.")
            else:
                if categoria == "fiis":
                    candidatos = sorted(
                        df_ops[df_ops["classe"].isin(["FII", "Fiagro", "FI-Infra"])]["ticker"]
                        .unique()
                        .tolist()
                    )
                else:
                    candidatos = sorted(
                        df_ops[df_ops["classe"].isin(["Ação", "Unit"])]["ticker"].unique().tolist()
                    )
                existentes = set(df_wl["ticker"].tolist()) if not df_wl.empty else set()
                novos = [t for t in candidatos if t not in existentes]
                if not novos:
                    st.info("Todos os ativos elegíveis da carteira já estão nesta lista.")
                else:
                    with st.spinner(f"Importando {len(novos)} ativo(s)..."):
                        ok, msg = executar_escrita(
                            lambda p: adicionar_watchlist(p, novos, categoria),
                            f"Importa watchlist {categoria}",
                        )
                    if ok:
                        st.session_state["flash_msg"] = (
                            "success",
                            f"Importado(s): {', '.join(novos)}",
                        )
                        st.rerun()
                    else:
                        st.error(msg)

    with col_upd:
        if st.button("🔄 Atualizar dados", key=f"upd_{categoria}", width="stretch"):
            carregar_fundamentus_acoes.clear()
            carregar_fundamentus_fiis.clear()
            buscar_ultimo_provento_fii_fundamentus.clear()
            buscar_dados_fundamentalistas.clear()
            st.rerun()

    if df_wl.empty:
        st.info(
            "Nenhum ativo cadastrado nesta categoria ainda. Adicione tickers acima ou clique em "
            "'Importar da carteira'."
        )
        return

    with st.spinner(f"Buscando dados automáticos de {titulo}..."):
        df_res = coletar_avaliados_categoria(categoria, ipca_ref, selic_ref)

    if categoria == "dividendos":
        exib = pd.DataFrame(
            {
                "Ticker": df_res["Ticker"],
                "Avaliação": df_res["Avaliação"],
                "Preço": df_res["Preço"].map(lambda v: fmt_brl(v) if v is not None else "—"),
                "DY 12m": df_res["DY 12m"].map(fmt_pct),
                "DPA 12m": df_res["DPA 12m"].map(lambda v: fmt_brl(v) if v is not None else "—"),
                "Preço Teto (6%)": df_res["Preço Teto"].map(lambda v: fmt_brl(v) if v is not None else "—"),
                "Margem Seg.": df_res["Margem Seg."].map(lambda v: fmt_pct(v, 2, sinal=True)),
                "Prêmio IPCA+": df_res["Prêmio IPCA+"].map(lambda v: fmt_pct(v, 2, sinal=True)),
                "P/L": df_res["P/L"].map(fmt_num),
                "P/VP": df_res["P/VP"].map(fmt_num),
                "ROE": df_res["ROE"].map(fmt_pct),
                "Margem Líq.": df_res["Margem Líq."].map(fmt_pct),
                "Dív./PL": df_res["Dív./PL"].map(fmt_num),
                "Motivo / Detalhes": df_res["Motivo"],
                "Setor": df_res["Setor"],
                "Fonte": df_res["Fonte"],
                "Status": df_res["Status"],
            }
        )
        legenda = (
            f"**Critérios (Dividendos):** DY ≥ 6% • 0 < P/L ≤ 15 • P/VP ≤ 2,0 • ROE ≥ 10% • "
            f"Margem Líq. > 0% • Dív./PL ≤ 1,5 • Prêmio IPCA+ (DY − {fmt_pct(ipca_ref)}) > 0%. "
            f"Eliminatórios: P/L ≤ 0 ou Margem Líq. ≤ 0%.  \n"
            f"**Método Barsi (ref. 12m):** DPA 12m = Preço × DY 12m • Preço Teto = DPA 12m ÷ 0,06 • "
            f"Margem Seg. = (Preço Teto − Preço) ÷ Preço (+ abaixo do teto / − acima do teto)."
        )
    elif categoria == "crescimento":
        exib = pd.DataFrame(
            {
                "Ticker": df_res["Ticker"],
                "Avaliação": df_res["Avaliação"],
                "Preço": df_res["Preço"].map(lambda v: fmt_brl(v) if v is not None else "—"),
                "P/L": df_res["P/L"].map(fmt_num),
                "EY (1/P/L)": df_res["EY"].map(fmt_pct),
                "Prêmio Selic": df_res["Prêmio Selic"].map(lambda v: fmt_pct(v, 2, sinal=True)),
                "P/VP": df_res["P/VP"].map(fmt_num),
                "ROE": df_res["ROE"].map(fmt_pct),
                "Cresc. Receita": df_res["Cresc. Receita"].map(fmt_pct),
                "Margem Líq.": df_res["Margem Líq."].map(fmt_pct),
                "EV/EBITDA": df_res["EV/EBITDA"].map(fmt_num),
                "Motivo / Detalhes": df_res["Motivo"],
                "Setor": df_res["Setor"],
                "Fonte": df_res["Fonte"],
                "Status": df_res["Status"],
            }
        )
        legenda = (
            f"**Critérios (Crescimento):** Cresc. Receita ≥ 10% • ROE ≥ 15% • Margem Líq. > 0% • "
            f"0 < P/L ≤ 25 • EV/EBITDA ≤ 15 • Prêmio Selic (EY − {fmt_pct(selic_ref)}) ≥ 0%. "
            f"Eliminatórios: P/L ≤ 0 ou Margem Líq. ≤ 0%."
        )
    else:
        exib = pd.DataFrame(
            {
                "Ticker": df_res["Ticker"],
                "Avaliação": df_res["Avaliação"],
                "Preço": df_res["Preço"].map(lambda v: fmt_brl(v) if v is not None else "—"),
                "DY 12m": df_res["DY 12m"].map(fmt_pct),
                "Prêmio IPCA+": df_res["Prêmio IPCA+"].map(lambda v: fmt_pct(v, 2, sinal=True)),
                "Últ. Prov.": df_res["Últ. Prov."].map(lambda v: fmt_brl(v, 4) if v is not None else "—"),
                "P/VP": df_res["P/VP"].map(fmt_num),
                "Mín 52s": df_res["Mín 52s"].map(lambda v: fmt_brl(v) if v is not None else "—"),
                "Máx 52s": df_res["Máx 52s"].map(lambda v: fmt_brl(v) if v is not None else "—"),
                "Motivo / Detalhes": df_res["Motivo"],
                "Fonte": df_res["Fonte"],
                "Status": df_res["Status"],
            }
        )
        legenda = (
            f"**Critérios (FIIs / Fiagros):** P/VP entre 0,80 e 1,05 • DY ≥ 8% • "
            f"Prêmio IPCA+ (DY − {fmt_pct(ipca_ref)}) ≥ +2,0% • Últ. Prov. > 0. "
            f"Eliminatórios: P/VP > 1,20 ou Últ. Prov. ≤ 0."
        )

    st.dataframe(exib, width="stretch", height="content", hide_index=True)
    st.caption(
        f"{legenda}  \n"
        "**Regra de classificação:** ✅ **Apto** (atendeu tudo) • "
        "⚠️ **Atenção** (1 falha ou algum dado ausente) • "
        "❌ **Inapto** (2+ falhas ou critério eliminatório)."
    )

    with st.expander("🗑️ Remover ticker desta lista"):
        opcoes = {int(r.id): str(r.ticker) for r in df_wl.itertuples(index=False)}
        id_rem = st.selectbox(
            "Selecione o ativo",
            options=list(opcoes.keys()),
            format_func=lambda k: opcoes[k],
            key=f"sel_rem_{categoria}",
        )
        if st.button("Remover", key=f"btn_rem_{categoria}"):
            with st.spinner("Removendo..."):
                ok, msg = executar_escrita(
                    lambda p: remover_watchlist(p, id_rem),
                    f"Remove watchlist {categoria}: {opcoes[id_rem]}",
                )
            if ok:
                st.session_state["flash_msg"] = ("success", f"{opcoes[id_rem]} removido de {titulo}.")
                st.rerun()
            else:
                st.error(msg)


def _chave_desconto_ativo(categoria: str, ativo: dict) -> tuple:
    """Menor tupla = ativo mais descontado pelos fundamentos dentro da categoria."""
    if categoria == "dividendos":
        ms = ativo.get("Margem Seg.")
        dy = ativo.get("DY 12m")
        ms_val = float(ms) if (ms is not None and not pd.isna(ms)) else -1e9
        dy_val = float(dy) if (dy is not None and not pd.isna(dy)) else -1e9
        return (-ms_val, -dy_val, ativo["Ticker"])
    if categoria == "crescimento":
        premio = ativo.get("Prêmio Selic")
        ev = ativo.get("EV/EBITDA")
        premio_val = float(premio) if (premio is not None and not pd.isna(premio)) else -1e9
        ev_val = float(ev) if (ev is not None and not pd.isna(ev)) else 1e9
        return (-premio_val, ev_val, ativo["Ticker"])
    # fiis: menor P/VP; empate -> maior DY 12m
    pvp = ativo.get("P/VP")
    dy = ativo.get("DY 12m")
    pvp_val = float(pvp) if (pvp is not None and not pd.isna(pvp)) else 1e9
    dy_val = float(dy) if (dy is not None and not pd.isna(dy)) else -1e9
    return (pvp_val, -dy_val, ativo["Ticker"])


def _simular_alocacao_inteligente(
    valor_aporte: float,
    categorias_cfg: list[tuple[str, str, float]],
    selecionados_por_cat: dict[str, list[dict]],
    estrategia: str = "desconto",
    limite_pct_ativo: float = 100.0,
) -> tuple[dict[str, dict[str, int]], float, list[str]]:
    """
    1) Distribui o orçamento de cada categoria conforme a estratégia:
       - "desconto": prioriza ativos mais descontados pelos fundamentos (respeitando teto % opcional por ativo).
       - "equilibrada": compra 1 unidade por vez priorizando o ativo com menor valor alocado.
    2) Junta as sobras em caixa global e compra unidades adicionais de qualquer ativo selecionado que caiba,
       priorizando a categoria mais abaixo da meta percentual teórica.
    """
    qtds: dict[str, dict[str, int]] = {chave: {} for chave, _, _ in categorias_cfg}
    alocado_ativo: dict[str, dict[str, float]] = {chave: {} for chave, _, _ in categorias_cfg}
    alocado_cat: dict[str, float] = {chave: 0.0 for chave, _, _ in categorias_cfg}
    orcamento_cat: dict[str, float] = {}
    sobra_cat: dict[str, float] = {}
    metas_cat: dict[str, float] = {chave: pct for chave, _, pct in categorias_cfg}
    compras_sobra: list[str] = []

    for chave, _, pct in categorias_cfg:
        ativos = selecionados_por_cat.get(chave, [])
        orc = valor_aporte * (pct / 100.0)
        orcamento_cat[chave] = orc
        saldo = orc
        teto_ativo = orc * (limite_pct_ativo / 100.0) if (estrategia == "desconto" and limite_pct_ativo < 100.0) else None

        for a in ativos:
            tk = a["Ticker"]
            qtds[chave][tk] = 0
            alocado_ativo[chave][tk] = 0.0

        # Fase 1: alocação dentro da categoria
        if estrategia == "desconto":
            ativos_ord = sorted(ativos, key=lambda a: _chave_desconto_ativo(chave, a))
            for a in ativos_ord:
                tk = a["Ticker"]
                preco = float(a["Preço"])
                if preco <= 0 or preco > saldo + 1e-9:
                    continue
                if teto_ativo is not None:
                    qtd_max_teto = math.floor((teto_ativo + 1e-9) / preco)
                    qtd_max_saldo = math.floor((saldo + 1e-9) / preco)
                    qtd_add = min(qtd_max_teto, qtd_max_saldo)
                else:
                    qtd_add = math.floor((saldo + 1e-9) / preco)

                if qtd_add > 0:
                    custo = qtd_add * preco
                    qtds[chave][tk] += qtd_add
                    alocado_ativo[chave][tk] += custo
                    alocado_cat[chave] += custo
                    saldo -= custo

            # Se sobrou saldo dentro da categoria porque o teto bloqueou, completa usando os mais descontados que caibam
            while ativos_ord and saldo > 0:
                viaveis = [a for a in ativos_ord if float(a["Preço"]) <= saldo + 1e-9]
                if not viaveis:
                    break
                escolhido = viaveis[0]
                tk = escolhido["Ticker"]
                preco = float(escolhido["Preço"])
                qtds[chave][tk] += 1
                alocado_ativo[chave][tk] += preco
                alocado_cat[chave] += preco
                saldo -= preco
        else:
            while ativos and saldo > 0:
                viaveis = [a for a in ativos if float(a["Preço"]) <= saldo + 1e-9]
                if not viaveis:
                    break
                escolhido = min(
                    viaveis,
                    key=lambda a: (alocado_ativo[chave][a["Ticker"]], -float(a["Preço"])),
                )
                tk = escolhido["Ticker"]
                preco = float(escolhido["Preço"])
                qtds[chave][tk] += 1
                alocado_ativo[chave][tk] += preco
                alocado_cat[chave] += preco
                saldo -= preco

        sobra_cat[chave] = max(saldo, 0.0)

    # Fase 2: reaproveita a sobra global entre todos os ativos selecionados
    sobra_global = sum(sobra_cat.values())
    todos_candidatos = [
        (chave, a)
        for chave, _, _ in categorias_cfg
        for a in selecionados_por_cat.get(chave, [])
    ]

    while todos_candidatos and sobra_global > 0:
        viaveis = [(ch, a) for ch, a in todos_candidatos if float(a["Preço"]) <= sobra_global + 1e-9]
        if not viaveis:
            break

        def _prioridade(item):
            ch, a = item
            pct_real = (alocado_cat[ch] / valor_aporte * 100.0) if valor_aporte > 0 else 0.0
            desvio_meta = pct_real - metas_cat[ch]  # mais negativo = mais atrasada
            if estrategia == "desconto":
                return (desvio_meta, _chave_desconto_ativo(ch, a))
            return (desvio_meta, alocado_ativo[ch][a["Ticker"]], -float(a["Preço"]))

        ch_esc, a_esc = min(viaveis, key=_prioridade)
        tk_esc = a_esc["Ticker"]
        preco_esc = float(a_esc["Preço"])
        qtds[ch_esc][tk_esc] += 1
        alocado_ativo[ch_esc][tk_esc] += preco_esc
        alocado_cat[ch_esc] += preco_esc
        sobra_global -= preco_esc
        compras_sobra.append(tk_esc)

    return qtds, max(sobra_global, 0.0), compras_sobra


def render_subaba_simulacao(ipca_ref: float, selic_ref: float) -> None:
    st.markdown("#### 🧮 Simulação de Aporte (apenas ativos `✅ Apto`)")
    st.caption(
        "Distribui o aporte respeitando a proporção entre categorias e reaproveitando sobras automaticamente "
        "para comprar qualquer ativo aprovado que caiba no saldo restante."
    )

    cv, cp1, cp2, cp3 = st.columns([1.8, 1.0, 1.0, 1.0])
    with cv:
        valor_aporte = st.number_input(
            "Valor do aporte (R$)",
            min_value=0.0,
            value=1000.00,
            step=100.00,
            format="%.2f",
            key="sim_valor_aporte",
        )
    with cp1:
        pct_div = st.number_input(
            "Dividendos (%)",
            min_value=0.0,
            max_value=100.0,
            value=50.0,
            step=5.0,
            format="%.1f",
            key="sim_pct_div",
        )
    with cp2:
        pct_cresc = st.number_input(
            "Crescimento (%)",
            min_value=0.0,
            max_value=100.0,
            value=20.0,
            step=5.0,
            format="%.1f",
            key="sim_pct_cresc",
        )
    with cp3:
        pct_fiis = st.number_input(
            "FIIs / Fiagros (%)",
            min_value=0.0,
            max_value=100.0,
            value=30.0,
            step=5.0,
            format="%.1f",
            key="sim_pct_fiis",
        )

    ce1, ce2, ce3 = st.columns([2.2, 1.4, 2.0])
    with ce1:
        modo_label = st.radio(
            "Estratégia dentro de cada categoria",
            options=[
                "Mais descontados (ranking fundamentalista)",
                "Equilibrada (diversificação livre)",
            ],
            horizontal=True,
            key="sim_estrategia",
        )
        estrategia = "desconto" if modo_label.startswith("Mais descontados") else "equilibrada"
    with ce2:
        if estrategia == "desconto":
            limite_pct_ativo = float(
                st.slider(
                    "Limite máx. por ativo na categoria (%)",
                    min_value=10,
                    max_value=100,
                    value=50,
                    step=10,
                    key="sim_limite_ativo",
                    help="Evita concentrar 100% da categoria em um único ativo. Use 100% para comprar sem trava.",
                )
            )
        else:
            limite_pct_ativo = 100.0
    with ce3:
        st.write("")
        filtrar_teto_div = st.checkbox(
            "Ocultar ações de Dividendos com Preço acima do Preço Teto (Barsi 6%)",
            value=True,
            key="sim_filtrar_teto_div",
        )

    if estrategia == "desconto":
        st.caption(
            "**Critério de desconto:** Dividendos = maior **Margem Seg. (Barsi)** • "
            "Crescimento = maior **Prêmio Selic (EY − Selic)** e menor **EV/EBITDA** • "
            "FIIs/Fiagros = menor **P/VP** e maior **DY 12m**."
        )

    soma_pct = round(pct_div + pct_cresc + pct_fiis, 2)
    if abs(soma_pct - 100.0) > 0.01:
        st.error(f"A soma das proporções precisa ser **100%** (atual: **{fmt_pct(soma_pct, 1)}**).")
        return

    if valor_aporte <= 0:
        st.info("Informe um valor de aporte maior que zero para calcular as quantidades.")
        return

    categorias_cfg = [
        ("dividendos", "💵 Ações de Dividendos", pct_div),
        ("crescimento", "🚀 Ações de Crescimento", pct_cresc),
        ("fiis", "🏢 FIIs / Fiagros", pct_fiis),
    ]

    with st.spinner("Carregando ativos aprovados nos filtros fundamentalistas..."):
        aptos_por_cat: dict[str, pd.DataFrame] = {}
        for chave, _, _ in categorias_cfg:
            df_av = coletar_avaliados_categoria(chave, ipca_ref, selic_ref)
            if not df_av.empty:
                df_ok = df_av[
                    (df_av["Avaliação"] == "✅ Apto")
                    & df_av["Preço"].notna()
                    & (pd.to_numeric(df_av["Preço"], errors="coerce") > 0)
                ].copy()
                if chave == "dividendos" and filtrar_teto_div and not df_ok.empty:
                    df_ok = df_ok[
                        df_ok["Preço Teto"].notna()
                        & (
                            pd.to_numeric(df_ok["Preço"], errors="coerce")
                            <= pd.to_numeric(df_ok["Preço Teto"], errors="coerce")
                        )
                    ].copy()
                if not df_ok.empty:
                    if estrategia == "desconto":
                        registros_ord = sorted(
                            df_ok.to_dict(orient="records"),
                            key=lambda r: _chave_desconto_ativo(chave, r),
                        )
                        df_ok = pd.DataFrame(registros_ord)
                    else:
                        df_ok = df_ok.sort_values("Ticker").reset_index(drop=True)
            else:
                df_ok = pd.DataFrame()
            aptos_por_cat[chave] = df_ok

    # Seleção dos ativos aprovados por categoria
    selecionados_por_cat: dict[str, list[dict]] = {}
    for chave, label_cat, pct_cat in categorias_cfg:
        if pct_cat <= 0:
            selecionados_por_cat[chave] = []
            continue
        df_aptos = aptos_por_cat[chave]
        if df_aptos.empty:
            selecionados_por_cat[chave] = []
            continue
        todos_tickers = df_aptos["Ticker"].tolist()
        escolhidos = st.multiselect(
            f"Ativos aprovados em {label_cat}",
            options=todos_tickers,
            default=todos_tickers,
            key=f"sim_sel_{chave}",
        )
        df_sel = df_aptos[df_aptos["Ticker"].isin(escolhidos)].copy()
        selecionados_por_cat[chave] = df_sel.to_dict(orient="records")

    qtds_sugeridas, sobra_final, compras_sobra = _simular_alocacao_inteligente(
        valor_aporte,
        categorias_cfg,
        selecionados_por_cat,
        estrategia=estrategia,
        limite_pct_ativo=limite_pct_ativo,
    )

    total_investido_geral = 0.0
    total_prov_mensal_est = 0.0
    linhas_resumo_cat = []

    for chave, label_cat, pct_cat in categorias_cfg:
        orcamento_cat = valor_aporte * (pct_cat / 100.0)
        st.markdown(f"##### {label_cat} — Meta {fmt_pct(pct_cat, 1)} ({fmt_brl(orcamento_cat)})")

        if pct_cat <= 0:
            st.caption("Proporção definida como 0% para esta categoria.")
            continue

        if aptos_por_cat[chave].empty:
            if chave == "dividendos" and filtrar_teto_div:
                st.warning(
                    f"Nenhum ativo **✅ Apto** abaixo do Preço Teto em **{label_cat}**."
                )
            else:
                st.warning(f"Nenhum ativo **✅ Apto** com cotação válida em **{label_cat}**.")
            continue

        ativos_sel = selecionados_por_cat[chave]
        if not ativos_sel:
            st.info(f"Selecione ao menos 1 ativo em {label_cat}.")
            continue

        linhas_cat = []
        investido_cat = 0.0
        for row in ativos_sel:
            tk = row["Ticker"]
            preco = float(row["Preço"])
            qtd = int(qtds_sugeridas[chave].get(tk, 0))
            valor_usado = qtd * preco
            investido_cat += valor_usado

            if qtd == 0:
                continue

            item_tabela = {
                "Ticker": tk,
                "Preço Atual": fmt_brl(preco),
                "Qtd Sugerida": qtd,
                "Valor Estimado": fmt_brl(valor_usado),
            }

            if chave == "dividendos":
                dy = row.get("DY 12m")
                prov_mensal = (
                    valor_usado * (float(dy) / 100.0) / 12.0
                    if (dy is not None and not pd.isna(dy))
                    else 0.0
                )
                total_prov_mensal_est += prov_mensal
                item_tabela["Margem Seg."] = fmt_pct(row.get("Margem Seg."), 2, sinal=True)
                item_tabela["DY 12m"] = fmt_pct(dy)
                item_tabela["Preço Teto (6%)"] = (
                    fmt_brl(row["Preço Teto"]) if row.get("Preço Teto") is not None else "—"
                )
                item_tabela["Prov. Mensal Est."] = fmt_brl(prov_mensal)
            elif chave == "fiis":
                dy = row.get("DY 12m")
                ult_prov = row.get("Últ. Prov.")
                if ult_prov is not None and not pd.isna(ult_prov) and float(ult_prov) > 0:
                    prov_mensal = qtd * float(ult_prov)
                elif dy is not None and not pd.isna(dy):
                    prov_mensal = valor_usado * (float(dy) / 100.0) / 12.0
                else:
                    prov_mensal = 0.0
                total_prov_mensal_est += prov_mensal
                item_tabela["P/VP"] = fmt_num(row.get("P/VP"))
                item_tabela["DY 12m"] = fmt_pct(dy)
                item_tabela["Prov. Mensal Est."] = fmt_brl(prov_mensal)
            else:
                item_tabela["Prêmio Selic"] = fmt_pct(row.get("Prêmio Selic"), 2, sinal=True)
                item_tabela["EV/EBITDA"] = fmt_num(row.get("EV/EBITDA"))
                item_tabela["P/L"] = fmt_num(row.get("P/L"))
                item_tabela["EY (1/P/L)"] = fmt_pct(row.get("EY"))

            linhas_cat.append(item_tabela)

        total_investido_geral += investido_cat
        pct_real_cat = (investido_cat / valor_aporte * 100.0) if valor_aporte > 0 else 0.0

        if linhas_cat:
            st.dataframe(pd.DataFrame(linhas_cat), width="stretch", height="content", hide_index=True)
            st.caption(
                f"**Subtotal {label_cat}:** **{fmt_brl(investido_cat)}** ({fmt_pct(pct_real_cat, 1)} do aporte)"
            )
        else:
            st.info(f"O saldo disponível não foi suficiente para alocar ativos em {label_cat}.")

        linhas_resumo_cat.append(
            {
                "Categoria": label_cat,
                "Meta Teórica": fmt_pct(pct_cat, 1),
                "Alocação Real": fmt_pct(pct_real_cat, 1),
                "Orçamento Teórico": fmt_brl(orcamento_cat),
                "Valor Alocado": fmt_brl(investido_cat),
            }
        )

    st.divider()
    st.markdown("##### 📌 Resumo Geral da Simulação")
    m1, m2, m3, m4 = st.columns(4)
    m1.metric("Aporte Informado", fmt_brl(valor_aporte))
    m2.metric("Total Alocado", fmt_brl(total_investido_geral))
    m3.metric("Sobra Final", fmt_brl(sobra_final))
    m4.metric(
        "Proventos Mensais Est.",
        fmt_brl(total_prov_mensal_est),
        help="Estimativa baseada no DY 12m (Dividendos) e no Último Provento (ou DY 12m) para FIIs.",
    )

    if compras_sobra:
        contagem = pd.Series(compras_sobra).value_counts()
        detalhe_sobra = ", ".join(f"{q}× {tk}" for tk, q in contagem.items())
        st.info(f"♻️ **Reaproveitamento de sobra:** foram adicionados **{detalhe_sobra}** para minimizar o saldo parado.")

    if sobra_final > 0:
        st.caption(
            f"Restaram **{fmt_brl(sobra_final)}** porque nenhum dos ativos selecionados possui cotação igual ou inferior a esse valor."
        )

    if linhas_resumo_cat:
        st.dataframe(pd.DataFrame(linhas_resumo_cat), width="stretch", height="content", hide_index=True)
    st.caption(
        "Simulação de apoio à decisão baseada nos preços atuais em cache e em quantidades inteiras (lote padrão/fracionário). "
        "Não constitui recomendação de compra."
    )


# ---------------------------------------------------------------------------
# Interface Principal
# ---------------------------------------------------------------------------

def main() -> None:
    if not validar_secrets():
        st.stop()

    if not tela_login():
        st.stop()

    if not st.session_state.get("db_sincronizado"):
        with st.spinner("Conectando ao repositório privado de dados..."):
            ok, msg = baixar_db_github(DB_PATH)
        if not ok:
            st.error(msg)
            if st.button("Tentar novamente"):
                st.rerun()
            st.stop()
        st.session_state["db_sincronizado"] = True
        if "criado no primeiro lançamento" in msg:
            st.session_state["flash_msg"] = ("info", msg)

    # Cabeçalho superior limpo com botão Sair no topo direito
    col_titulo, col_sair = st.columns([8, 1])
    with col_titulo:
        st.title("📈 Sistema LSR B3 — Controle de Investimentos")
    with col_sair:
        st.write("")
        if st.button("🚪 Sair", width="stretch"):
            for chave in ("autenticado", "db_sincronizado", "github_db_sha", "ultimo_sync", "itens_nota"):
                st.session_state.pop(chave, None)
            st.rerun()

    if "flash_msg" in st.session_state:
        tipo, texto = st.session_state.pop("flash_msg")
        if tipo == "success":
            st.success(texto)
        elif tipo == "info":
            st.info(texto)
        else:
            st.error(texto)

    df_ops = carregar_operacoes()
    df_prov = carregar_proventos()
    df_pos = calcular_posicoes(df_ops)
    df_evol = calcular_evolucao_mensal(df_ops, df_prov)
    classes_map = mapa_classes_existentes(df_ops)

    aba_resumo, aba_ops, aba_prov, aba_fund, aba_cfg = st.tabs(
        [
            "📊 Resumo Mensal",
            "🧾 Operações (Nota)",
            "💰 Proventos / Dividendos",
            "🔎 Análise Fundamentalista",
            "⚙️ Configurações",
        ]
    )

    # --- ABA 1: RESUMO MENSAL ---
    with aba_resumo:
        mes_atual = agora_ms().strftime("%Y-%m")
        if not df_evol.empty:
            meses_disp = sorted(df_evol["mes_iso"].tolist(), reverse=True)
            if mes_atual not in meses_disp:
                meses_disp = [mes_atual] + meses_disp
        else:
            meses_disp = [mes_atual]

        mes_sel = st.selectbox(
            "Mês de referência",
            options=meses_disp,
            format_func=fmt_mes,
            index=0,
        )

        total_custo = float(df_pos["custo_total"].sum()) if not df_pos.empty else 0.0
        total_prov_geral = float(df_prov["valor_liquido"].sum()) if not df_prov.empty else 0.0

        aporte_mes = 0.0
        prov_mes = 0.0
        if not df_evol.empty:
            linha_mes = df_evol[df_evol["mes_iso"] == mes_sel]
            if not linha_mes.empty:
                aporte_mes = float(linha_mes["aporte_liq"].iloc[0])
                prov_mes = float(linha_mes["proventos_total"].iloc[0])

        c1, c2, c3, c4 = st.columns(4)
        c1.metric("Carteira (Custo)", fmt_brl(total_custo))
        c2.metric(f"Aportes Líq. ({fmt_mes(mes_sel)})", fmt_brl(aporte_mes))
        c3.metric(f"Proventos ({fmt_mes(mes_sel)})", fmt_brl(prov_mes))
        c4.metric("Proventos Acumulados", fmt_brl(total_prov_geral))

        st.subheader("Evolução Mensal — Aportes e Proventos")
        if df_evol.empty:
            st.info("Nenhum lançamento cadastrado ainda. Use as abas 'Operações (Nota)' ou 'Proventos' para começar.")
        else:
            df_chart = pd.DataFrame(
                {
                    "Mês": df_evol["mes_iso"],
                    "Proventos (R$)": df_evol["proventos_total"],
                }
            )
            st.bar_chart(df_chart, x="Mês", y="Proventos (R$)", width="stretch")

            df_evol_exib = df_evol.sort_values("mes_iso", ascending=False).copy()
            tabela_evol = pd.DataFrame(
                {
                    "Mês": df_evol_exib["Mês"],
                    "Compras": df_evol_exib["compras"].map(fmt_brl),
                    "Vendas": df_evol_exib["vendas"].map(fmt_brl),
                    "IRRF (Dedo-duro)": df_evol_exib["irrf"].map(fmt_brl),
                    "Aporte Líquido": df_evol_exib["aporte_liq"].map(fmt_brl),
                    "Dividendos": df_evol_exib["dividendos"].map(fmt_brl),
                    "JCP": df_evol_exib["jcp"].map(fmt_brl),
                    "Rendimentos": df_evol_exib["rendimentos"].map(fmt_brl),
                    "Total Proventos": df_evol_exib["proventos_total"].map(fmt_brl),
                }
            )
            st.dataframe(tabela_evol, width="stretch", height="content", hide_index=True)

        col_esq, col_dir = st.columns(2)
        with col_esq:
            st.subheader(f"Proventos por Classe ({fmt_mes(mes_sel)})")
            sub_p_mes = df_prov[df_prov["mes"] == mes_sel] if not df_prov.empty else pd.DataFrame()
            if sub_p_mes.empty:
                st.info("Sem proventos registrados neste mês.")
            else:
                grp_classe_p = (
                    sub_p_mes.groupby("classe", as_index=False)["valor_liquido"]
                    .sum()
                    .sort_values("valor_liquido", ascending=False)
                )
                total_p_m = float(grp_classe_p["valor_liquido"].sum())
                grp_classe_p["pct"] = grp_classe_p["valor_liquido"] / total_p_m * 100.0 if total_p_m > 0 else 0.0
                st.dataframe(
                    pd.DataFrame(
                        {
                            "Classe": grp_classe_p["classe"],
                            "Valor": grp_classe_p["valor_liquido"].map(fmt_brl),
                            "% do Mês": grp_classe_p["pct"].map(lambda v: fmt_pct(v, 1)),
                        }
                    ),
                    width="stretch",
                    height="content",
                    hide_index=True,
                )

        with col_dir:
            st.subheader("Alocação Atual por Classe (Custo)")
            if df_pos.empty:
                st.info("Sem posições abertas no momento.")
            else:
                grp_classe_a = (
                    df_pos.groupby("classe", as_index=False)["custo_total"]
                    .sum()
                    .sort_values("custo_total", ascending=False)
                )
                grp_classe_a["pct"] = grp_classe_a["custo_total"] / total_custo * 100.0 if total_custo > 0 else 0.0
                st.dataframe(
                    pd.DataFrame(
                        {
                            "Classe": grp_classe_a["classe"],
                            "Custo Total": grp_classe_a["custo_total"].map(fmt_brl),
                            "% Carteira": grp_classe_a["pct"].map(lambda v: fmt_pct(v, 1)),
                        }
                    ),
                    width="stretch",
                    height="content",
                    hide_index=True,
                )

        st.subheader("Posição Atual da Carteira")
        if df_pos.empty:
            st.info("Cadastre sua primeira nota de corretagem na aba 'Operações (Nota)'.")
        else:
            prov_por_ticker: dict[str, float] = {}
            if not df_prov.empty:
                grp_pt = df_prov.groupby("ticker", as_index=False)["valor_liquido"].sum()
                prov_por_ticker = dict(zip(grp_pt["ticker"], grp_pt["valor_liquido"]))

            pos_exib = df_pos.copy()
            pos_exib["prov_acum"] = pos_exib["ticker"].map(lambda t: prov_por_ticker.get(t, 0.0))
            pos_exib["pct"] = pos_exib["custo_total"] / total_custo * 100.0 if total_custo > 0 else 0.0

            st.dataframe(
                pd.DataFrame(
                    {
                        "Ticker": pos_exib["ticker"],
                        "Classe": pos_exib["classe"],
                        "Qtd": pos_exib["quantidade"].map(fmt_qtd),
                        "Preço Médio": pos_exib["preco_medio"].map(fmt_brl),
                        "Custo Total": pos_exib["custo_total"].map(fmt_brl),
                        "Proventos Acum.": pos_exib["prov_acum"].map(fmt_brl),
                        "% Carteira": pos_exib["pct"].map(lambda v: fmt_pct(v, 1)),
                    }
                ),
                width="stretch",
                height="content",
                hide_index=True,
            )

    # --- ABA 2: OPERAÇÕES (NOTA DE CORRETAGEM) ---
    with aba_ops:
        st.subheader("Lançar Nota de Corretagem")
        if "itens_nota" not in st.session_state:
            st.session_state["itens_nota"] = []

        cn1, cn2, cn3 = st.columns([1.4, 1.2, 1.4])
        numero_nota = cn1.text_input("Nº da Nota de Corretagem", placeholder="Ex.: 123456")
        data_nota = cn2.date_input("Data do pregão", value=agora_ms().date(), format="DD/MM/YYYY")
        taxas_nota = cn3.number_input(
            "Taxas e emolumentos totais da nota (R$)",
            min_value=0.0,
            value=0.0,
            step=0.01,
            format="%.2f",
            help="Valor único que será rateado proporcionalmente entre todos os ativos desta nota.",
        )

        st.markdown("**Adicionar ativo à nota**")
        ci1, ci2, ci3, ci4, ci5 = st.columns([1.2, 1.1, 1.0, 1.0, 1.2])
        item_ticker = ci1.text_input("Ticker", placeholder="Ex.: PETR4", key="nota_ticker")
        item_classe = ci2.selectbox("Classe", CLASSES_B3, key="nota_classe")
        item_tipo = ci3.selectbox("Operação", ["Compra", "Venda"], key="nota_tipo")
        item_qtd = ci4.number_input("Quantidade (inteira)", min_value=1, value=1, step=1, format="%d", key="nota_qtd")
        item_preco = ci5.number_input("Preço unit. (R$)", min_value=0.01, value=10.00, step=0.01, format="%.2f", key="nota_preco")

        item_irrf = 0.0
        if item_tipo == "Venda":
            item_irrf = st.number_input(
                "IRRF / Imposto dedo-duro desta venda (R$)",
                min_value=0.0,
                value=0.0,
                step=0.01,
                format="%.2f",
                key="nota_irrf",
            )

        if st.button("➕ Adicionar item na nota"):
            t_limpo = normalizar_ticker(item_ticker)
            if not t_limpo:
                st.error("Informe o ticker do ativo.")
            else:
                st.session_state["itens_nota"].append(
                    {
                        "ticker": t_limpo,
                        "classe": item_classe,
                        "tipo_operacao": item_tipo,
                        "quantidade": int(item_qtd),
                        "preco_unitario": float(item_preco),
                        "irrf": float(item_irrf) if item_tipo == "Venda" else 0.0,
                    }
                )
                st.rerun()

        if st.session_state["itens_nota"]:
            st.markdown("**Prévia da Nota (com rateio automático de taxas)**")
            previa = ratear_taxas_itens(st.session_state["itens_nota"], taxas_nota)
            df_previa = pd.DataFrame(previa)
            st.dataframe(
                pd.DataFrame(
                    {
                        "#": range(1, len(df_previa) + 1),
                        "Ticker": df_previa["ticker"],
                        "Classe": df_previa["classe"],
                        "Operação": df_previa["tipo_operacao"],
                        "Qtd": df_previa["quantidade"].map(fmt_qtd),
                        "Preço Unit.": df_previa["preco_unitario"].map(fmt_brl),
                        "Valor Bruto": df_previa["valor_bruto"].map(fmt_brl),
                        "Taxas Rateadas": df_previa["taxas_rateadas"].map(lambda v: fmt_brl(v, 4)),
                        "IRRF": df_previa["irrf"].map(fmt_brl),
                        "Preço Efetivo": df_previa["custo_unit_efetivo"].map(lambda v: fmt_brl(v, 4)),
                        "Total Líquido": df_previa["valor_liquido"].map(fmt_brl),
                    }
                ),
                width="stretch",
                height="content",
                hide_index=True,
            )

            obs_nota = st.text_input("Observação da nota (opcional)", key="nota_obs")
            cb1, cb2 = st.columns([2, 1])
            if cb1.button("💾 Salvar Nota de Corretagem", type="primary", width="stretch"):
                if not numero_nota.strip():
                    st.error("Informe o número da nota de corretagem.")
                else:
                    with st.spinner("Salvando nota e sincronizando com o GitHub..."):
                        ok, msg = executar_escrita(
                            lambda path: inserir_nota_corretagem(
                                path,
                                numero_nota,
                                data_nota.strftime("%Y-%m-%d"),
                                previa,
                                obs_nota,
                            ),
                            f"Nota {numero_nota.strip()} ({data_nota.strftime('%Y-%m-%d')})",
                        )
                    if ok:
                        st.session_state["itens_nota"] = []
                        st.session_state["flash_msg"] = (
                            "success",
                            f"Nota {numero_nota.strip()} salva com {len(previa)} item(ns)! {msg}",
                        )
                        st.rerun()
                    else:
                        st.error(msg)

            if cb2.button("🧹 Limpar itens da nota", width="stretch"):
                st.session_state["itens_nota"] = []
                st.rerun()

        st.divider()
        st.subheader("Histórico de Operações")
        if df_ops.empty:
            st.info("Nenhuma operação registrada ainda.")
        else:
            ops_desc = df_ops.sort_values(["data_operacao", "id"], ascending=False).copy()
            ops_desc["total"] = (
                ops_desc["quantidade"] * ops_desc["preco_unitario"]
                + ops_desc.apply(
                    lambda r: r["taxas"] if r["tipo_operacao"] == "Compra" else -(r["taxas"] + r["irrf"]),
                    axis=1,
                )
            )
            st.dataframe(
                pd.DataFrame(
                    {
                        "ID": ops_desc["id"],
                        "Nota": ops_desc["numero_nota"].replace("", "—"),
                        "Data": ops_desc["data_operacao"].map(fmt_data_br),
                        "Ticker": ops_desc["ticker"],
                        "Classe": ops_desc["classe"],
                        "Tipo": ops_desc["tipo_operacao"],
                        "Qtd": ops_desc["quantidade"].map(fmt_qtd),
                        "Preço Unit.": ops_desc["preco_unitario"].map(fmt_brl),
                        "Taxas Rateadas": ops_desc["taxas"].map(lambda v: fmt_brl(v, 4)),
                        "IRRF": ops_desc["irrf"].map(fmt_brl),
                        "Total Líquido": ops_desc["total"].map(fmt_brl),
                        "Obs.": ops_desc["observacao"],
                    }
                ),
                width="stretch",
                height="content",
                hide_index=True,
            )

            with st.expander("🗑️ Excluir operação ou nota inteira"):
                modo_del = st.radio(
                    "O que deseja remover?",
                    ["Apenas uma operação", "Nota de corretagem inteira"],
                    horizontal=True,
                )
                if modo_del == "Apenas uma operação":
                    opcoes_op = {
                        int(r.id): (
                            f"ID {int(r.id)} | Nota {r.numero_nota or '—'} | {fmt_data_br(r.data_operacao)} | "
                            f"{r.tipo_operacao} {fmt_qtd(r.quantidade)} {r.ticker}"
                        )
                        for r in ops_desc.itertuples(index=False)
                    }
                    id_excluir = st.selectbox(
                        "Selecione a operação",
                        options=list(opcoes_op.keys()),
                        format_func=lambda k: opcoes_op[k],
                    )
                    if st.button("Confirmar exclusão da operação"):
                        with st.spinner("Excluindo e sincronizando..."):
                            ok, msg = executar_escrita(
                                lambda path: excluir_operacao(path, id_excluir),
                                f"Remove operacao ID {id_excluir}",
                            )
                        if ok:
                            st.session_state["flash_msg"] = ("success", f"Operação ID {id_excluir} removida.")
                            st.rerun()
                        else:
                            st.error(msg)
                else:
                    notas = sorted([n for n in ops_desc["numero_nota"].unique().tolist() if n.strip()], reverse=True)
                    if not notas:
                        st.info("Não há notas numeradas para excluir.")
                    else:
                        nota_sel = st.selectbox("Selecione o número da nota", notas)
                        if st.button("Confirmar exclusão da nota inteira"):
                            with st.spinner("Excluindo nota e sincronizando..."):
                                ok, msg = executar_escrita(
                                    lambda path: excluir_nota(path, nota_sel),
                                    f"Remove nota {nota_sel}",
                                )
                            if ok:
                                st.session_state["flash_msg"] = ("success", f"Nota {nota_sel} removida.")
                                st.rerun()
                            else:
                                st.error(msg)

    # --- ABA 3: PROVENTOS / DIVIDENDOS ---
    with aba_prov:
        st.subheader("Registrar Provento / Dividendo")
        tickers_carteira = sorted(df_ops["ticker"].unique().tolist()) if not df_ops.empty else []

        cp1, cp2, cp3 = st.columns([1.2, 1.1, 1.1])
        opcoes_tk = tickers_carteira + ["Outro (digitar)"]
        sel_tk = cp1.selectbox("Ativo", opcoes_tk, key="prov_tk_sel")
        if sel_tk == "Outro (digitar)":
            ticker_prov = normalizar_ticker(cp1.text_input("Digite o ticker", key="prov_tk_manual"))
        else:
            ticker_prov = sel_tk

        data_com = cp2.date_input("Data COM", value=agora_ms().date(), format="DD/MM/YYYY", key="prov_data_com")
        data_pg = cp3.date_input("Data de pagamento", value=agora_ms().date(), format="DD/MM/YYYY", key="prov_data_pg")

        qtd_com = quantidade_na_data(df_ops, ticker_prov, data_com.strftime("%Y-%m-%d")) if ticker_prov else 0

        if ticker_prov:
            if qtd_com > 0:
                st.info(
                    f"📌 Quantidade de **{ticker_prov}** em carteira na **Data COM ({data_com.strftime('%d/%m/%Y')})**: "
                    f"**{fmt_qtd(qtd_com)} cota(s)/ação(ões)**"
                )
            else:
                st.warning(
                    f"Nenhum saldo de **{ticker_prov}** encontrado até a Data COM ({data_com.strftime('%d/%m/%Y')})."
                )

        cp4, cp5, cp6 = st.columns([1.1, 1.2, 1.1])
        classe_default = classes_map.get(ticker_prov, CLASSES_B3[0])
        idx_classe = CLASSES_B3.index(classe_default) if classe_default in CLASSES_B3 else 0
        classe_p = cp4.selectbox("Classe", CLASSES_B3, index=idx_classe, key="prov_classe")
        tipo_p = cp5.selectbox("Tipo de provento", TIPOS_PROVENTO, key="prov_tipo")
        valor_cota = cp6.number_input(
            "Valor líquido por ação/cota (R$)",
            min_value=0.0,
            value=0.0,
            step=0.0001,
            format="%.4f",
            key="prov_val_cota",
        )

        total_calc = float(valor_cota) * int(qtd_com)
        st.metric(
            "Total líquido calculado (Valor por cota × Qtd na Data COM)",
            fmt_brl(total_calc),
            help=f"{fmt_brl(valor_cota, 4)} × {fmt_qtd(qtd_com)}",
        )

        obs_p = st.text_input("Observação (opcional)", key="prov_obs")
        if st.button("💾 Salvar provento", type="primary"):
            if not ticker_prov:
                st.error("Selecione ou informe o ticker do ativo.")
            elif qtd_com <= 0:
                st.error("Não é possível calcular o provento com quantidade 0 na Data COM.")
            elif valor_cota <= 0:
                st.error("Informe um valor líquido por ação/cota maior que zero.")
            else:
                with st.spinner("Salvando e sincronizando com o GitHub..."):
                    ok, msg = executar_escrita(
                        lambda path: inserir_provento(
                            path,
                            data_com.strftime("%Y-%m-%d"),
                            data_pg.strftime("%Y-%m-%d"),
                            ticker_prov,
                            classe_p,
                            tipo_p,
                            valor_cota,
                            qtd_com,
                            total_calc,
                            obs_p,
                        ),
                        f"Provento {ticker_prov} (COM {data_com.strftime('%Y-%m-%d')})",
                    )
                if ok:
                    st.session_state["flash_msg"] = (
                        "success",
                        f"Provento de {fmt_brl(total_calc)} ({fmt_qtd(qtd_com)} × {fmt_brl(valor_cota, 4)}) salvo!",
                    )
                    st.rerun()
                else:
                    st.error(msg)

        st.divider()
        st.subheader("Histórico de Proventos")
        if df_prov.empty:
            st.info("Nenhum provento registrado ainda.")
        else:
            prov_desc = df_prov.sort_values(["data_pagamento", "id"], ascending=False).copy()
            st.dataframe(
                pd.DataFrame(
                    {
                        "ID": prov_desc["id"],
                        "Data COM": prov_desc["data_com"].map(fmt_data_br),
                        "Data Pagamento": prov_desc["data_pagamento"].map(fmt_data_br),
                        "Ticker": prov_desc["ticker"],
                        "Classe": prov_desc["classe"],
                        "Tipo": prov_desc["tipo_provento"],
                        "Qtd COM": prov_desc["qtd_data_com"].map(fmt_qtd),
                        "Valor/Cota": prov_desc["valor_por_cota"].map(lambda v: fmt_brl(v, 4)),
                        "Total Líquido": prov_desc["valor_liquido"].map(fmt_brl),
                        "Obs.": prov_desc["observacao"],
                    }
                ),
                width="stretch",
                height="content",
                hide_index=True,
            )

            with st.expander("🗑️ Excluir um provento"):
                opcoes_p = {
                    int(r.id): (
                        f"ID {int(r.id)} | COM {fmt_data_br(r.data_com)} | Pg {fmt_data_br(r.data_pagamento)} | "
                        f"{r.ticker} ({fmt_brl(r.valor_liquido)})"
                    )
                    for r in prov_desc.itertuples(index=False)
                }
                id_prov_excluir = st.selectbox(
                    "Selecione o provento para remover",
                    options=list(opcoes_p.keys()),
                    format_func=lambda k: opcoes_p[k],
                )
                if st.button("Confirmar exclusão do provento"):
                    with st.spinner("Excluindo e sincronizando..."):
                        ok, msg = executar_escrita(
                            lambda path: excluir_provento(path, id_prov_excluir),
                            f"Remove provento ID {id_prov_excluir}",
                        )
                    if ok:
                        st.session_state["flash_msg"] = ("success", f"Provento ID {id_prov_excluir} removido.")
                        st.rerun()
                    else:
                        st.error(msg)

    # --- ABA 4: ANÁLISE FUNDAMENTALISTA ---
    with aba_fund:
        st.subheader("Análise Fundamentalista Automática (B3)")
        st.caption(
            "Fonte principal: **Fundamentus** (em lote, sem chave e cache de 12h). "
            "Complemento automático: **bolsai** → **Yahoo Finance (`.SA`)**."
        )

        selic_bcb, selic_data = buscar_selic_bcb()
        selic_default = float(selic_bcb) if selic_bcb is not None else 12.25

        cr1, cr2, cr3 = st.columns([1.2, 1.2, 2.0])
        with cr1:
            ipca_ref = st.number_input(
                "Tesouro IPCA+ de referência (% a.a.)",
                min_value=0.0,
                max_value=20.0,
                value=6.50,
                step=0.10,
                format="%.2f",
                key="ref_ipca_mais",
                help="Taxa real anual usada no Prêmio de Risco de Dividendos e FIIs.",
            )
        with cr2:
            selic_ref = st.number_input(
                "Selic Meta (% a.a.)",
                min_value=0.0,
                max_value=30.0,
                value=selic_default,
                step=0.25,
                format="%.2f",
                key="ref_selic_meta",
                help="Carregada automaticamente do Banco Central (SGS série 432). Usada no Prêmio de Risco de Crescimento.",
            )
        with cr3:
            st.write("")
            if selic_bcb is not None:
                st.caption(f"🟢 Selic obtida do **BCB (SGS 432)**: **{fmt_pct(selic_bcb)} a.a.** (ref. {selic_data})")
            else:
                st.caption("🟠 BCB indisponível no momento — usando valor manual de Selic.")

        sub_div, sub_cresc, sub_fiis, sub_sim = st.tabs(
            [
                "💵 Ações de Dividendos",
                "🚀 Ações de Crescimento",
                "🏢 FIIs / Fiagros",
                "🧮 Simulação de Aporte",
            ]
        )
        with sub_div:
            render_subaba_fundamentalista("dividendos", "Ações de Dividendos", df_ops, ipca_ref, selic_ref)
        with sub_cresc:
            render_subaba_fundamentalista("crescimento", "Ações de Crescimento", df_ops, ipca_ref, selic_ref)
        with sub_fiis:
            render_subaba_fundamentalista("fiis", "FIIs / Fiagros", df_ops, ipca_ref, selic_ref)
        with sub_sim:
            render_subaba_simulacao(ipca_ref, selic_ref)

    # --- ABA 5: CONFIGURAÇÕES ---
    with aba_cfg:
        st.subheader("Configurações e Sincronização")
        sync_label = st.session_state.get("ultimo_sync", "—")
        tem_arquivo = st.session_state.get("github_db_sha") is not None
        bolsai_status = "Configurada (fallback)" if _bolsai_key() else "Não configurada"
        bolsai_rem = st.session_state.get("bolsai_remaining")

        st.write(f"**Status do banco remoto:** {'Conectado' if tem_arquivo else 'Aguardando 1º registro'}")
        st.write(f"**Última sincronização:** {sync_label}")
        st.write(f"**Repositório de dados:** `{st.secrets['GITHUB_REPO']}`")
        st.write(
            f"**API bolsai:** {bolsai_status}"
            + (f" — Cota restante: `{bolsai_rem}`" if bolsai_rem is not None else "")
        )

        cc1, cc2 = st.columns(2)
        with cc1:
            if st.button("🔄 Sincronizar do GitHub", width="stretch"):
                with st.spinner("Baixando versão mais recente..."):
                    ok, msg = baixar_db_github(DB_PATH)
                st.session_state["flash_msg"] = ("success" if ok else "error", msg)
                st.rerun()

        with cc2:
            if DB_PATH.exists():
                st.download_button(
                    "⬇️ Baixar backup (.db)",
                    data=DB_PATH.read_bytes(),
                    file_name=f"investimentos_{agora_ms().strftime('%Y-%m-%d')}.db",
                    mime="application/octet-stream",
                    width="stretch",
                )

        st.divider()
        with st.expander("🔍 Diagnóstico da API bolsai (inspecionar JSON bruto)"):
            if not _bolsai_key():
                st.warning("Configure `BOLSAI_API_KEY` nos Secrets do Streamlit para testar a API.")
            else:
                cd1, cd2, cd3 = st.columns([1.4, 1.2, 1.0])
                diag_ticker = cd1.text_input("Ticker para teste", value="BBAS3", key="diag_tk")
                diag_tipo = cd2.selectbox("Tipo de endpoint", ["Ação (/fundamentals)", "Cotação (/stocks/quote)", "FII (/fiis)"], key="diag_tipo")
                cd3.write("")
                if cd3.button("Testar endpoint", key="btn_diag_bolsai", width="stretch"):
                    tk_t = normalizar_ticker(diag_ticker)
                    if diag_tipo.startswith("Ação"):
                        ep = f"/fundamentals/{tk_t}"
                    elif diag_tipo.startswith("Cotação"):
                        ep = f"/stocks/{tk_t}/quote"
                    else:
                        ep = f"/fiis/{tk_t}"
                    with st.spinner(f"Consultando {ep}..."):
                        bruto, st_code, rem = _bolsai_get_raw(ep)
                    st.write(f"**Endpoint:** `{ep}` | **HTTP:** `{st_code}` | **Cota restante:** `{rem}`")
                    if bruto is not None:
                        st.markdown("**Chaves após desempacotamento:**")
                        desemp = _desempacotar_bolsai(bruto)
                        st.code(", ".join(sorted(desemp.keys())) if desemp else "Vazio")
                        st.markdown("**JSON bruto retornado:**")
                        st.json(bruto)
                    else:
                        st.error("Nenhum JSON retornado (verifique o ticker, o status HTTP ou a cota diária).")


if __name__ == "__main__":
    main()
