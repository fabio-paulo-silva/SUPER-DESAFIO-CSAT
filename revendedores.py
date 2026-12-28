"""Base de revendedores dos ciclos x pedidos x respostas do CSAT (página Ativação CSAT).

Regra da pesquisa (definida pelo negócio):
- o revendedor recebe a pesquisa após o 1º pedido do ciclo (quem fez pedido aparece como A0);
- a pesquisa fica ativa por VALIDADE dias; depois expira e só renova com o próximo pedido do ciclo
  faturado depois da expiração.
- o convite chega, na prática, 1 dia após o faturamento do pedido (conferido cruzando o "Código do
  pedido" das pesquisas com a base de pedidos: ~80% chegam em D+1 do faturamento).
Pedidos cancelados não contam.

Uma base por ciclo em dCentros/Revendedores (colunas Cod Ciclo, Cod ER, Cod Revendedor, Atividade...);
pedidos em dCentros/Dados Vendas (todas as planilhas .xlsx, com CodigoPedido, Pessoa, DataFaturamento,
CicloIndicador).

Gera dois conjuntos:
- público (vai para dados.js): contagens por ER x cidade do ciclo mais recente, sem nomes;
- local (ativacao.js, fora do GitHub; vai criptografado para o site): lista nominal com telefone.
  Linha: [cod, er, nome, cidade, atividade, fone, dia_resposta, nota_sup, ciclo, n_pedidos, convite]
"""
import datetime as dt
import glob
import os
import re

import pandas as pd

ATIVOS = {"I", "R", "A0"}
VALIDADE = 14          # dias que a pesquisa fica ativa
DIAS_CONVITE = 1       # convite chega D+1 do faturamento
FONE_COLS = re.compile(r"(celular|telefone|fone|whats|contato|numero|número)", re.I)


def _ler(arq):
    if arq.lower().endswith(".csv"):
        # o separador muda conforme a exportação (";" ou ","): decide pela 1ª linha
        enc = "utf-8"
        try:
            primeira = open(arq, encoding=enc).readline()
        except UnicodeDecodeError:
            enc = "latin-1"
            primeira = open(arq, encoding=enc).readline()
        sep = ";" if primeira.count(";") >= primeira.count(",") else ","
        b = pd.read_csv(arq, sep=sep, dtype=str, encoding=enc)
    else:
        b = pd.read_excel(arq, dtype=str)
    b.columns = [str(c).strip() for c in b.columns]
    return b


def _col(b, *nomes):
    low = {c.lower(): c for c in b.columns}
    for n in nomes:
        if n.lower() in low:
            return low[n.lower()]
    return None


def ler_bases(pasta):
    """Retorna ({ciclo: (base, arquivo)}, base de telefones, arquivo). Escolhe pelo conteúdo, não pelo nome.
    Se houver mais de um arquivo do mesmo ciclo, vale o mais recente."""
    arqs = sorted(glob.glob(os.path.join(pasta, "dCentros", "Revendedores", "*.csv")) +
                  glob.glob(os.path.join(pasta, "dCentros", "Revendedores", "*.xlsx")),
                  key=os.path.getmtime, reverse=True)
    bases, fones, arq_f = {}, None, None
    for a in arqs:
        if os.path.basename(a).startswith("~$"):
            continue
        b = _ler(a)
        low = [c.lower() for c in b.columns]
        if "cod er" in low and "atividade" in low:
            c_ciclo = _col(b, "Cod Ciclo", "Ciclo")
            ciclo = str(b[c_ciclo].mode().iat[0]).strip()
            bases.setdefault(ciclo, (b, a))
        elif fones is None and any(FONE_COLS.search(c) for c in b.columns):
            fones, arq_f = b, a
    return bases, fones, arq_f


def _ciclo_iso(v):
    """'16/2026' -> '202616'."""
    m = re.match(r"\s*(\d{1,2})\s*/\s*(\d{4})", str(v or ""))
    return f"{m.group(2)}{int(m.group(1)):02d}" if m else None


def ler_pedidos(pasta):
    """Pedidos não cancelados: DataFrame com k (revendedor), ciclo (AAAACC), fat (data de faturamento)."""
    arqs = [a for a in glob.glob(os.path.join(pasta, "dCentros", "Dados Vendas", "**", "*.xlsx"), recursive=True)
            if not os.path.basename(a).startswith("~$")]
    partes = []
    for a in arqs:
        try:
            d = pd.read_excel(a, dtype=str, engine="calamine")
        except Exception:
            d = pd.read_excel(a, dtype=str)
        d.columns = [str(c).strip() for c in d.columns]
        c_rev = _col(d, "Pessoa")
        c_fat = _col(d, "DataFaturamento")
        c_cic = _col(d, "CicloIndicador", "Ciclo Captação")
        if not (c_rev and c_fat and c_cic):
            continue   # ex.: pedidos de pessoa jurídica (sem código de revendedor)
        c_sit = _col(d, "SituaçãoComercial", "SituacaoComercial")
        c_canc = _col(d, "CicloCancelamento")
        c_ped = _col(d, "CodigoPedido")
        ok = pd.Series(True, index=d.index)
        if c_sit:
            ok &= ~d[c_sit].fillna("").str.strip().str.lower().str.startswith("cancel")
        if c_canc:
            ok &= d[c_canc].fillna("").str.strip() == ""
        d = d[ok]
        partes.append(pd.DataFrame({
            "ped": d[c_ped].astype(str).str.replace(r"\.0$", "", regex=True) if c_ped else "",
            "k": d[c_rev].astype(str).str.strip().str.replace(r"\.0$", "", regex=True).str.lstrip("0"),
            "ciclo": d[c_cic].map(_ciclo_iso),
            "fat": pd.to_datetime(d[c_fat].astype(str).str.slice(0, 10), format="%d/%m/%Y", errors="coerce"),
        }))
    if not partes:
        return None, 0
    p = pd.concat(partes, ignore_index=True).dropna(subset=["fat", "ciclo"])
    p = p.drop_duplicates(subset=["ped"]) if p["ped"].ne("").all() else p
    return p, len(arqs)


def convites(p):
    """{(k, ciclo): (n_pedidos, data do último convite ISO)} pela regra de validade."""
    out = {}
    um = dt.timedelta(days=DIAS_CONVITE)
    val = dt.timedelta(days=VALIDADE)
    for (k, ciclo), g in p.sort_values("fat").groupby(["k", "ciclo"], sort=False):
        conv = fim = None
        for f in g["fat"]:
            c = f.to_pydatetime() + um
            if fim is None or c >= fim:          # fim = 1º dia já expirado
                conv, fim = c, c + val
        out[(k, ciclo)] = (len(g), conv.strftime("%Y-%m-%d"))
    return out


def _fone(v):
    if v is None or pd.isna(v):
        return None
    d = re.sub(r"\D", "", str(v)).lstrip("0")
    if d.startswith("55") and len(d) in (12, 13):
        d = d[2:]
    if len(d) == 10 and d[2] in "6789":
        d = d[:2] + "9" + d[2:]
    if len(d) != 11 or d[2] != "9" or d[:2] < "11":
        return None
    return "55" + d


def montar(pasta, df_survey, codigos, cidade_idx):
    """df_survey: respostas (todas as ERs) com colunas rev, ciclo, dia, sup, celular."""
    bases, fb, arq_f = ler_bases(pasta)
    if not bases:
        return None, None
    fone_base = {}
    if fb is not None:
        c_id = _col(fb, "ID", "Cod Revendedor", "Código do Revendedor", "Código Revendedor")
        c_tel = next((c for c in fb.columns if FONE_COLS.search(c)), None)
        if c_id and c_tel:
            fone_base = {str(k).strip().lstrip("0"): _fone(v) for k, v in zip(fb[c_id], fb[c_tel])}

    todas = df_survey.copy()
    todas["k"] = todas["rev"].astype(str).str.strip().str.lstrip("0")
    # celular mais recente que o revendedor informou em qualquer pesquisa do ano
    cel = todas.dropna(subset=["celular"]).sort_values("dia").drop_duplicates("k", keep="last")
    fone_pesq = {k: _fone(v) for k, v in zip(cel["k"], cel["celular"])}

    ped, n_arq = ler_pedidos(pasta)
    conv = convites(ped) if ped is not None else {}
    if ped is not None:
        print(f"pedidos: {len(ped)} não cancelados em {n_arq} planilhas · ciclos {sorted(ped['ciclo'].unique())[-3:]}")

    ciclos = sorted(bases)
    lista, agg, arquivos = [], {}, []
    for ciclo in ciclos:
        b, arq = bases[ciclo]
        arquivos.append(os.path.basename(arq))
        c_ciclo = _col(b, "Cod Ciclo", "Ciclo")
        c_er = _col(b, "Cod ER", "Código ER", "ER")
        c_rev = _col(b, "Cod Revendedor", "Código do Revendedor", "Revendedor")
        c_nome = _col(b, "Nome Revendedor", "Nome")
        c_cid = _col(b, "Cidade")
        c_atv = _col(b, "Atividade")
        c_fone = next((c for c in b.columns if FONE_COLS.search(c)), None)
        if not all([c_ciclo, c_er, c_rev, c_atv]):
            print("base de revendedores sem as colunas esperadas:", arq, list(b.columns))
            continue
        b = b[(b[c_ciclo].astype(str).str.strip() == ciclo) & (b[c_er].isin(codigos))].copy()
        b["k"] = b[c_rev].astype(str).str.strip().str.lstrip("0")
        # entra quem está ativo (I, R, A0) ou tem pedido no ciclo
        b = b[b[c_atv].str.strip().isin(ATIVOS) | b["k"].map(lambda k: (k, ciclo) in conv)]
        b = b.drop_duplicates("k")
        if ciclo == ciclos[-1] and len(ciclos) > 1:
            # ciclo recém-aberto: quem já comprou e ainda não está na base entra com o cadastro do ciclo anterior (A0)
            ant = bases[ciclos[-2]][0].copy()
            if all(c in ant.columns for c in (c_er, c_rev, c_atv)):
                ant["k"] = ant[c_rev].astype(str).str.strip().str.lstrip("0")
                tem = set(b["k"])
                ant = ant[ant[c_er].isin(codigos) & ant["k"].map(lambda k: (k, ciclo) in conv and k not in tem)]
                ant = ant.drop_duplicates("k")
                ant[c_atv] = "A0"
                print(f"ciclo {ciclo}: {len(b)} da base do ciclo + {len(ant)} compradores com cadastro do ciclo {ciclos[-2]}")
                b = pd.concat([b, ant], ignore_index=True)

        s = todas[todas["ciclo"].astype(str).str.strip() == ciclo].copy()
        s = s.sort_values("dia").drop_duplicates("k", keep="first")
        resp = dict(zip(s["k"], zip(s["dia"], s["sup"])))

        n0 = len(lista)
        for vals in b.itertuples(index=False, name=None):
            row = dict(zip(b.columns, vals))
            k = row["k"]
            cid = str(row.get(c_cid) or "").strip().upper() if c_cid else ""
            if cid and cid not in cidade_idx:
                cidade_idx[cid] = len(cidade_idx)
            ci = cidade_idx.get(cid, -1)
            rsp = resp.get(k)
            nota = None if rsp is None or pd.isna(rsp[1]) else int(rsp[1])
            npd, cv = conv.get((k, ciclo), (0, None))
            lista.append([row[c_rev].strip(), row[c_er], (row.get(c_nome) or "").strip().title() if c_nome else "",
                          ci, row[c_atv].strip(),
                          (_fone(row.get(c_fone)) if c_fone else None) or fone_base.get(k) or fone_pesq.get(k),
                          rsp[0] if rsp else None, nota, ciclo, npd, cv])
            a = agg.setdefault(ciclo, {}).setdefault((row[c_er], ci), [0, 0])
            a[0] += 1
            a[1] += 1 if rsp else 0
        cl = lista[n0:]
        hoje = dt.date.today().isoformat()
        fim = lambda c: (dt.date.fromisoformat(c) + dt.timedelta(days=VALIDADE)).isoformat()
        pend = [x for x in cl if not x[6]]
        ativas = [x for x in pend if x[10] and fim(x[10]) > hoje]
        print(f"revendedores ciclo {ciclo}: {len(cl)} (ativos ou com pedido) nas ERs do desafio, "
              f"{len(cl) - len(pend)} responderam · {sum(1 for x in cl if x[9])} com pedido na base · "
              f"sem resposta: {len(ativas)} com pesquisa ativa, {len(pend) - len(ativas)} expirada ou sem pedido · "
              f"{sum(1 for x in ativas if x[5])} ativas com celular")

    # ciclo que abre no painel: o mais recente que já tem resposta (um ciclo recém-aberto não vira padrão vazio)
    com_resp = {x[8] for x in lista if x[6]}
    ultimo = max(com_resp) if com_resp else ciclos[-1]
    publico = {"ciclo": ultimo, "por_er_cidade": [[er, ci, a[0], a[1]] for (er, ci), a in agg.get(ultimo, {}).items()]}
    local = {"ciclo": ultimo, "ciclos": ciclos, "validade": VALIDADE, "dias_convite": DIAS_CONVITE,
             "pedidos_ate": ped["fat"].max().strftime("%Y-%m-%d") if ped is not None and len(ped) else None,
             "arquivo": ", ".join(arquivos), "com_fone": sum(1 for x in lista if x[5]),
             "fonte_fone": os.path.basename(arq_f) if arq_f else "pesquisas CSAT do ano", "revendedores": lista}
    return publico, local
