import base64
import hmac
import sqlite3
import tempfile
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd
import requests
import streamlit as st

st.set_page_config(
    page_title="Controle de Investimentos B3",
    page_icon="📈",
    layout="wide",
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

REQUIRED_SECRETS = (
    "GITHUB_TOKEN",
    "GITHUB_REPO",
    "GITHUB_BRANCH",
    "GITHUB_DB_PATH",
    "APP_PASSWORD",
)

DB_PATH = Path(tempfile.gettempdir()) / "controle_investimentos_b3.db"


def agora_ms() -> datetime:
    return datetime.now(TZ_MS)


def fmt_brl(valor: float) -> str:
    s = f"{float(valor):,.2f}"
    return "R$ " + s.replace(",", "X").replace(".", ",").replace("X", ".")


def fmt_qtd(valor: float) -> str:
    if abs(valor - round(valor)) < 1e-6:
        return f"{int(round(valor)):,}".replace(",", ".")
    return (
        f"{valor:,.4f}"
        .rstrip("0")
        .rstrip(".")
        .replace(",", "X")
        .replace(".", ",")
        .replace("X", ".")
    )


def fmt_mes(ym: str) -> str:
    partes = str(ym).split("-")
    if len(partes) == 2:
        return f"{partes[1]}/{partes[0]}"
    return str(ym)


def fmt_data_br(iso_str: str) -> str:
    try:
        return datetime.strptime(str(iso_str)[:10], "%Y-%m-%d").strftime("%d/%m/%Y")
    except ValueError:
        return str(iso_str)


def normalizar_ticker(valor: str) -> str:
    return valor.strip().upper().replace(" ", "")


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

    st.title("📈 Controle de Investimentos B3")
    st.write("Acesso protegido. Digite sua senha para continuar.")

    with st.form("form_login"):
        senha_digitada = st.text_input("Senha", type="password")
        entrar = st.form_submit_button("Entrar", type="primary")

    if entrar:
        senha_correta = str(st.secrets["APP_PASSWORD"])
        if hmac.compare_digest(senha_digitada, senha_correta):
            st.session_state["autenticado"] = True
            st.rerun()
        else:
            st.error("Senha incorreta.")

    return False


# ---------------------------------------------------------------------------
# Banco de dados SQLite local + Sincronização com GitHub Contents API
# ---------------------------------------------------------------------------

def init_db(db_path: Path) -> None:
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS operacoes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                data_operacao TEXT NOT NULL,
                ticker TEXT NOT NULL,
                classe TEXT NOT NULL,
                tipo_operacao TEXT NOT NULL,
                quantidade REAL NOT NULL,
                preco_unitario REAL NOT NULL,
                taxas REAL NOT NULL DEFAULT 0.0,
                observacao TEXT DEFAULT '',
                criado_em TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS proventos (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                data_pagamento TEXT NOT NULL,
                ticker TEXT NOT NULL,
                classe TEXT NOT NULL,
                tipo_provento TEXT NOT NULL,
                valor_liquido REAL NOT NULL,
                observacao TEXT DEFAULT '',
                criado_em TEXT NOT NULL
            )
            """
        )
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
            "Verifique se o GITHUB_TOKEN é válido e tem acesso Contents (Read and write).",
        )
    if resp.status_code == 404:
        return (
            False,
            "Repositório de dados não encontrado (HTTP 404). "
            "Confira o valor de GITHUB_REPO e se o token tem acesso a esse repositório.",
        )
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
        return (
            False,
            f"Erro HTTP {resp.status_code} ao ler o GitHub: {resp.text[:200]}",
        )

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
            "Clique em 'Sincronizar do GitHub' na barra lateral e tente novamente.",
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
            SELECT id, data_operacao, ticker, classe, tipo_operacao,
                   quantidade, preco_unitario, taxas, observacao
            FROM operacoes
            ORDER BY data_operacao ASC, id ASC
            """,
            conn,
        )
    finally:
        conn.close()

    if not df.empty:
        df["quantidade"] = pd.to_numeric(df["quantidade"], errors="coerce").fillna(0.0)
        df["preco_unitario"] = pd.to_numeric(df["preco_unitario"], errors="coerce").fillna(0.0)
        df["taxas"] = pd.to_numeric(df["taxas"], errors="coerce").fillna(0.0)
        df["mes"] = df["data_operacao"].astype(str).str.slice(0, 7)
    return df


def carregar_proventos() -> pd.DataFrame:
    init_db(DB_PATH)
    conn = sqlite3.connect(DB_PATH)
    try:
        df = pd.read_sql_query(
            """
            SELECT id, data_pagamento, ticker, classe, tipo_provento,
                   valor_liquido, observacao
            FROM proventos
            ORDER BY data_pagamento ASC, id ASC
            """,
            conn,
        )
    finally:
        conn.close()

    if not df.empty:
        df["valor_liquido"] = pd.to_numeric(df["valor_liquido"], errors="coerce").fillna(0.0)
        df["mes"] = df["data_pagamento"].astype(str).str.slice(0, 7)
    return df


def mapa_classes_existentes(df_ops: pd.DataFrame) -> dict[str, str]:
    if df_ops.empty:
        return {}
    return dict(zip(df_ops["ticker"].astype(str), df_ops["classe"].astype(str)))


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
            {"classe": str(row.classe), "quantidade": 0.0, "custo_total": 0.0, "preco_medio": 0.0},
        )
        qtd = float(row.quantidade)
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
            if pos["quantidade"] <= 1e-9:
                pos["quantidade"] = 0.0
                pos["custo_total"] = 0.0
                pos["preco_medio"] = 0.0

    linhas = [
        {
            "ticker": ticker,
            "classe": dados["classe"],
            "quantidade": dados["quantidade"],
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
        if not df_ops.empty:
            sub_ops = df_ops[df_ops["mes"] == mes]
            sub_c = sub_ops[sub_ops["tipo_operacao"] == "Compra"]
            sub_v = sub_ops[sub_ops["tipo_operacao"] == "Venda"]
            if not sub_c.empty:
                compras = float((sub_c["quantidade"] * sub_c["preco_unitario"] + sub_c["taxas"]).sum())
            if not sub_v.empty:
                vendas = float((sub_v["quantidade"] * sub_v["preco_unitario"] - sub_v["taxas"]).sum())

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
                "aporte_liq": compras - vendas,
                "dividendos": dividendos,
                "jcp": jcp,
                "rendimentos": rendimentos,
                "outros": outros,
                "proventos_total": total_prov,
            }
        )

    return pd.DataFrame(linhas)


def inserir_operacao(
    db_path: Path,
    data_op: str,
    ticker: str,
    classe: str,
    tipo_op: str,
    quantidade: float,
    preco_unit: float,
    taxas: float,
    obs: str,
) -> None:
    conn = sqlite3.connect(db_path)
    try:
        if tipo_op == "Venda":
            cur = conn.execute(
                """
                SELECT tipo_operacao, quantidade
                FROM operacoes
                WHERE ticker = ? AND data_operacao <= ?
                """,
                (ticker, data_op),
            )
            saldo = 0.0
            for t_row, q_row in cur.fetchall():
                saldo += float(q_row) if t_row == "Compra" else -float(q_row)
            if quantidade > saldo + 1e-9:
                raise ValueError(
                    f"Saldo insuficiente para vender {fmt_qtd(quantidade)} de {ticker} "
                    f"em {fmt_data_br(data_op)} (disponível até essa data: {fmt_qtd(max(saldo, 0.0))})."
                )

        conn.execute(
            """
            INSERT INTO operacoes (
                data_operacao, ticker, classe, tipo_operacao,
                quantidade, preco_unitario, taxas, observacao, criado_em
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                data_op,
                ticker,
                classe,
                tipo_op,
                float(quantidade),
                float(preco_unit),
                float(taxas),
                obs.strip(),
                agora_ms().isoformat(timespec="seconds"),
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


def inserir_provento(
    db_path: Path,
    data_pg: str,
    ticker: str,
    classe: str,
    tipo_prov: str,
    valor_liq: float,
    obs: str,
) -> None:
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            """
            INSERT INTO proventos (
                data_pagamento, ticker, classe, tipo_provento,
                valor_liquido, observacao, criado_em
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                data_pg,
                ticker,
                classe,
                tipo_prov,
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

    with st.sidebar:
        st.header("📈 Carteira B3")
        sync_label = st.session_state.get("ultimo_sync", "—")
        tem_arquivo = st.session_state.get("github_db_sha") is not None
        st.caption(
            f"Banco remoto: {'conectado' if tem_arquivo else 'aguardando 1º registro'}\n\n"
            f"Última sincronização: {sync_label}"
        )

        if st.button("🔄 Sincronizar do GitHub", width="stretch"):
            with st.spinner("Baixando versão mais recente..."):
                ok, msg = baixar_db_github(DB_PATH)
            st.session_state["flash_msg"] = ("success" if ok else "error", msg)
            st.rerun()

        if DB_PATH.exists():
            st.download_button(
                "⬇️ Baixar backup (.db)",
                data=DB_PATH.read_bytes(),
                file_name=f"investimentos_{agora_ms().strftime('%Y-%m-%d')}.db",
                mime="application/octet-stream",
                width="stretch",
            )

        st.divider()
        if st.button("🚪 Sair", width="stretch"):
            for chave in ("autenticado", "db_sincronizado", "github_db_sha", "ultimo_sync"):
                st.session_state.pop(chave, None)
            st.rerun()

    st.title("📈 Controle de Investimentos — B3")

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

    aba_resumo, aba_ops, aba_prov = st.tabs(
        ["📊 Resumo Mensal", "💼 Operações (Compra/Venda)", "💰 Proventos / Dividendos"]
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
            st.info("Nenhum lançamento cadastrado ainda. Use as abas 'Operações' ou 'Proventos' para começar.")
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
                    "Aporte Líquido": df_evol_exib["aporte_liq"].map(fmt_brl),
                    "Dividendos": df_evol_exib["dividendos"].map(fmt_brl),
                    "JCP": df_evol_exib["jcp"].map(fmt_brl),
                    "Rendimentos": df_evol_exib["rendimentos"].map(fmt_brl),
                    "Outros Prov.": df_evol_exib["outros"].map(fmt_brl),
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
                grp_classe_p["pct"] = (
                    grp_classe_p["valor_liquido"] / total_p_m * 100.0 if total_p_m > 0 else 0.0
                )
                st.dataframe(
                    pd.DataFrame(
                        {
                            "Classe": grp_classe_p["classe"],
                            "Valor": grp_classe_p["valor_liquido"].map(fmt_brl),
                            "% do Mês": grp_classe_p["pct"].map(lambda v: f"{v:.1f}%".replace(".", ",")),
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
                grp_classe_a["pct"] = (
                    grp_classe_a["custo_total"] / total_custo * 100.0 if total_custo > 0 else 0.0
                )
                st.dataframe(
                    pd.DataFrame(
                        {
                            "Classe": grp_classe_a["classe"],
                            "Custo Total": grp_classe_a["custo_total"].map(fmt_brl),
                            "% Carteira": grp_classe_a["pct"].map(lambda v: f"{v:.1f}%".replace(".", ",")),
                        }
                    ),
                    width="stretch",
                    height="content",
                    hide_index=True,
                )

        st.subheader(f"Proventos por Ativo ({fmt_mes(mes_sel)})")
        if df_prov.empty or df_prov[df_prov["mes"] == mes_sel].empty:
            st.info("Nenhum provento recebido neste mês.")
        else:
            sub_p_mes = df_prov[df_prov["mes"] == mes_sel]
            grp_ativo_p = (
                sub_p_mes.groupby(["ticker", "classe", "tipo_provento"], as_index=False)["valor_liquido"]
                .sum()
                .sort_values("valor_liquido", ascending=False)
            )
            st.dataframe(
                pd.DataFrame(
                    {
                        "Ticker": grp_ativo_p["ticker"],
                        "Classe": grp_ativo_p["classe"],
                        "Tipo": grp_ativo_p["tipo_provento"],
                        "Valor Líquido": grp_ativo_p["valor_liquido"].map(fmt_brl),
                    }
                ),
                width="stretch",
                height="content",
                hide_index=True,
            )

        st.subheader("Posição Atual da Carteira")
        if df_pos.empty:
            st.info("Cadastre sua primeira compra na aba 'Operações (Compra/Venda)'.")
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
                        "% Carteira": pos_exib["pct"].map(lambda v: f"{v:.1f}%".replace(".", ",")),
                    }
                ),
                width="stretch",
                height="content",
                hide_index=True,
            )

    # --- ABA 2: OPERAÇÕES ---
    with aba_ops:
        st.subheader("Registrar Compra ou Venda")
        with st.form("form_operacao", clear_on_submit=True):
            col1, col2, col3, col4 = st.columns(4)
            data_op = col1.date_input("Data da operação", value=agora_ms().date(), format="DD/MM/YYYY")
            ticker_op = col2.text_input("Ticker (ex.: PETR4, CPTS11, DIVO11)")
            classe_op = col3.selectbox("Classe", CLASSES_B3)
            tipo_op = col4.selectbox("Operação", ["Compra", "Venda"])

            col5, col6, col7 = st.columns(3)
            qtd_op = col5.number_input("Quantidade", min_value=0.0001, value=1.0, step=1.0, format="%.4f")
            preco_op = col6.number_input("Preço unitário (R$)", min_value=0.0, value=0.0, step=0.01, format="%.2f")
            taxas_op = col7.number_input("Taxas / Emolumentos (R$)", min_value=0.0, value=0.0, step=0.01, format="%.2f")

            obs_op = st.text_input("Observação (opcional)")
            salvar_op = st.form_submit_button("Salvar operação", type="primary")

        if salvar_op:
            ticker_limpo = normalizar_ticker(ticker_op)
            if not ticker_limpo:
                st.error("Informe o ticker do ativo (ex.: PETR4, CPTS11).")
            elif preco_op <= 0:
                st.error("Informe um preço unitário maior que zero.")
            else:
                def _gravar(path: Path) -> None:
                    inserir_operacao(
                        path,
                        data_op.strftime("%Y-%m-%d"),
                        ticker_limpo,
                        classe_op,
                        tipo_op,
                        qtd_op,
                        preco_op,
                        taxas_op,
                        obs_op,
                    )

                with st.spinner("Salvando e sincronizando com o GitHub..."):
                    ok, msg = executar_escrita(
                        _gravar,
                        f"{tipo_op} {ticker_limpo} ({data_op.strftime('%Y-%m-%d')})",
                    )
                if ok:
                    st.session_state["flash_msg"] = (
                        "success",
                        f"{tipo_op} de {fmt_qtd(qtd_op)} {ticker_limpo} salva! {msg}",
                    )
                    st.rerun()
                else:
                    st.error(msg)

        st.subheader("Histórico de Operações")
        if df_ops.empty:
            st.info("Nenhuma operação registrada ainda.")
        else:
            ops_desc = df_ops.sort_values(["data_operacao", "id"], ascending=False).copy()
            ops_desc["total"] = (
                ops_desc["quantidade"] * ops_desc["preco_unitario"]
                + ops_desc.apply(
                    lambda r: r["taxas"] if r["tipo_operacao"] == "Compra" else -r["taxas"],
                    axis=1,
                )
            )
            st.dataframe(
                pd.DataFrame(
                    {
                        "ID": ops_desc["id"],
                        "Data": ops_desc["data_operacao"].map(fmt_data_br),
                        "Ticker": ops_desc["ticker"],
                        "Classe": ops_desc["classe"],
                        "Tipo": ops_desc["tipo_operacao"],
                        "Qtd": ops_desc["quantidade"].map(fmt_qtd),
                        "Preço Unit.": ops_desc["preco_unitario"].map(fmt_brl),
                        "Taxas": ops_desc["taxas"].map(fmt_brl),
                        "Total Líquido": ops_desc["total"].map(fmt_brl),
                        "Obs.": ops_desc["observacao"],
                    }
                ),
                width="stretch",
                height="content",
                hide_index=True,
            )

            with st.expander("🗑️ Excluir uma operação"):
                opcoes_op = {
                    int(r.id): (
                        f"ID {int(r.id)} | {fmt_data_br(r.data_operacao)} | "
                        f"{r.tipo_operacao} {fmt_qtd(r.quantidade)} {r.ticker} ({fmt_brl(r.preco_unitario)})"
                    )
                    for r in ops_desc.itertuples(index=False)
                }
                id_excluir = st.selectbox(
                    "Selecione a operação para remover",
                    options=list(opcoes_op.keys()),
                    format_func=lambda k: opcoes_op[k],
                )
                if st.button("Confirmar exclusão da operação", key="btn_del_op"):
                    with st.spinner("Excluindo e sincronizando..."):
                        ok, msg = executar_escrita(
                            lambda path: excluir_operacao(path, id_excluir),
                            f"Remove operacao ID {id_excluir}",
                        )
                    if ok:
                        st.session_state["flash_msg"] = ("success", f"Operação ID {id_excluir} removida. {msg}")
                        st.rerun()
                    else:
                        st.error(msg)

    # --- ABA 3: PROVENTOS ---
    with aba_prov:
        st.subheader("Registrar Provento / Dividendo")
        with st.form("form_provento", clear_on_submit=True):
            c1, c2, c3, c4 = st.columns(4)
            data_pg = c1.date_input("Data de pagamento", value=agora_ms().date(), format="DD/MM/YYYY")
            ticker_p = c2.text_input("Ticker (ex.: CPTS11, DIVO11, PETR4)")
            classe_p = c3.selectbox("Classe", ["Auto (da carteira)"] + CLASSES_B3)
            tipo_p = c4.selectbox("Tipo de provento", TIPOS_PROVENTO)

            c5, c6 = st.columns([1, 2])
            valor_liq = c5.number_input("Valor líquido recebido (R$)", min_value=0.0, value=0.0, step=0.01, format="%.2f")
            obs_p = c6.text_input("Observação (opcional)")
            salvar_prov = st.form_submit_button("Salvar provento", type="primary")

        if salvar_prov:
            ticker_limpo = normalizar_ticker(ticker_p)
            if not ticker_limpo:
                st.error("Informe o ticker do ativo.")
            elif valor_liq <= 0:
                st.error("Informe um valor líquido maior que zero.")
            else:
                classe_final = classe_p
                if classe_final == "Auto (da carteira)":
                    if ticker_limpo in classes_map:
                        classe_final = classes_map[ticker_limpo]
                    else:
                        classe_final = ""

                if not classe_final:
                    st.error(
                        f"O ticker {ticker_limpo} ainda não está na sua carteira. "
                        "Selecione a classe manualmente (Ação, FII, ETF, BDR etc.)."
                    )
                else:
                    def _gravar_prov(path: Path) -> None:
                        inserir_provento(
                            path,
                            data_pg.strftime("%Y-%m-%d"),
                            ticker_limpo,
                            classe_final,
                            tipo_p,
                            valor_liq,
                            obs_p,
                        )

                    with st.spinner("Salvando e sincronizando com o GitHub..."):
                        ok, msg = executar_escrita(
                            _gravar_prov,
                            f"Provento {ticker_limpo} ({data_pg.strftime('%Y-%m-%d')})",
                        )
                    if ok:
                        st.session_state["flash_msg"] = (
                            "success",
                            f"Provento de {fmt_brl(valor_liq)} ({ticker_limpo}) salvo! {msg}",
                        )
                        st.rerun()
                    else:
                        st.error(msg)

        st.subheader("Histórico de Proventos")
        if df_prov.empty:
            st.info("Nenhum provento registrado ainda.")
        else:
            prov_desc = df_prov.sort_values(["data_pagamento", "id"], ascending=False).copy()
            st.dataframe(
                pd.DataFrame(
                    {
                        "ID": prov_desc["id"],
                        "Data Pagamento": prov_desc["data_pagamento"].map(fmt_data_br),
                        "Ticker": prov_desc["ticker"],
                        "Classe": prov_desc["classe"],
                        "Tipo": prov_desc["tipo_provento"],
                        "Valor Líquido": prov_desc["valor_liquido"].map(fmt_brl),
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
                        f"ID {int(r.id)} | {fmt_data_br(r.data_pagamento)} | "
                        f"{r.ticker} - {r.tipo_provento} ({fmt_brl(r.valor_liquido)})"
                    )
                    for r in prov_desc.itertuples(index=False)
                }
                id_prov_excluir = st.selectbox(
                    "Selecione o provento para remover",
                    options=list(opcoes_p.keys()),
                    format_func=lambda k: opcoes_p[k],
                )
                if st.button("Confirmar exclusão do provento", key="btn_del_prov"):
                    with st.spinner("Excluindo e sincronizando..."):
                        ok, msg = executar_escrita(
                            lambda path: excluir_provento(path, id_prov_excluir),
                            f"Remove provento ID {id_prov_excluir}",
                        )
                    if ok:
                        st.session_state["flash_msg"] = (
                            "success",
                            f"Provento ID {id_prov_excluir} removido. {msg}",
                        )
                        st.rerun()
                    else:
                        st.error(msg)


if __name__ == "__main__":
    main()
