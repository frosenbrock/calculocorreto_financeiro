"""Painel financeiro do calculocorreto: receita do site x investimento em Ads.

Rodar:  python app.py            (porta 8737 por padrão)
        PORT=9000 python app.py
"""

import os
from calendar import monthrange
from datetime import date, datetime, timedelta, timezone

from flask import Flask, redirect, render_template, request, url_for

import db
import queries
import sync

app = Flask(__name__)
# Sem debug, o Jinja cacheia o template e a página fica servindo HTML velho
# mesmo depois de editar. Recarrega sempre e revalida o static pelo mtime.
app.config["TEMPLATES_AUTO_RELOAD"] = True
app.jinja_env.auto_reload = True
app.config["SEND_FILE_MAX_AGE_DEFAULT"] = 0


def brl(v):
    """R$ 1.234,56 — número ausente vira travessão, não zero."""
    if v is None:
        return "—"
    s = f"{v:,.2f}".replace(",", "_").replace(".", ",").replace("_", ".")
    return f"R$ {s}"


def num(v):
    if v is None:
        return "—"
    return f"{int(v):,}".replace(",", ".")


app.add_template_filter(brl, "brl")
app.add_template_filter(num, "num")

# ordem do dropdown; chave -> rótulo
PRESETS = {
    "today": "Today",
    "yesterday": "Yesterday",
    "7d": "7 days",
    "30d": "30 days",
    "90d": "90 days",
    "12m": "12 months",
    "this_month": "This Month",
    "last_month": "Last Month",
    "ytd": "Year to Date",
    "all": "All Time",
}
PRESET_PADRAO = "30d"


def preset_range(key, hoje, dmin, dmax):
    """Converte o preset em (início, fim) de janela.

    Datas "para trás" contam a partir do último dia com dado (`dmax`), que é o
    que o dono espera ao olhar um painel histórico — "7 days" significa os 7
    dias com movimento, não os 7 dias do calendário se a coleta parou.
    """
    fim = _parse(dmax, hoje) if isinstance(dmax, str) else (dmax or hoje)
    if key == "today":
        return hoje, hoje
    if key == "yesterday":
        ontem = hoje - timedelta(days=1)
        return ontem, ontem
    if key == "7d":
        return fim - timedelta(days=6), fim
    if key == "30d":
        return fim - timedelta(days=29), fim
    if key == "90d":
        return fim - timedelta(days=89), fim
    if key == "12m":
        ano, mes = fim.year - 1, fim.month
        dia = min(fim.day, monthrange(ano, mes)[1])
        return date(ano, mes, dia), fim
    if key == "this_month":
        return fim.replace(day=1), fim
    if key == "last_month":
        primeiro = fim.replace(day=1)
        ultimo = primeiro - timedelta(days=1)
        return ultimo.replace(day=1), ultimo
    if key == "ytd":
        return date(fim.year, 1, 1), fim
    if key == "all":
        inicio = _parse(dmin, fim) if isinstance(dmin, str) else (dmin or fim)
        return inicio, fim
    return None


def _parse(s, default):
    try:
        return datetime.strptime(s, "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return default


def _compact(v):
    """Rótulo curto para eixo: 1.2k em vez de 1.234."""
    if v >= 1000:
        return f"{v/1000:.1f}k".replace(".", ",")
    return f"{v:.0f}"


def _path(points):
    if not points:
        return ""
    return "M " + " L ".join(f"{x:.1f} {y:.1f}" for x, y in points)


def build_chart(rows, width=1000, height=250, hoje=None):
    """Gráfico de linhas/área com eixos, grade e tooltip por dia.

    Três séries no mesmo eixo (R$): receita do site, gasto em Ads e receita
    atribuída. O eixo Y é compartilhado para a comparação ser honesta — escalas
    separadas fariam o gasto parecer do tamanho da receita.
    """
    rows = [r for r in rows if r["gasto"] or r["receita"] or r["impressoes"]]
    if len(rows) < 2:
        return None

    ml, mr, mt, mb = 46, 12, 12, 26
    plot_w = width - ml - mr
    plot_h = height - mt - mb

    vmax = max(
        max(r["receita"] for r in rows),
        max(r["gasto"] for r in rows),
        max(r["atribuida"] for r in rows),
    )
    # teto "redondo" para a grade não ficar em 3.847
    passo = 10 ** max(0, len(str(int(vmax))) - 1)
    for mult in (1, 1.5, 2, 2.5, 5, 10):
        if vmax <= passo * mult:
            vmax = passo * mult
            break
    vmax = vmax or 1

    n = len(rows)
    def xy(i, v):
        x = ml + (plot_w * i / (n - 1))
        y = mt + plot_h - (plot_h * v / vmax)
        return x, y

    hoje = hoje or date.today().isoformat()
    series = []
    for key, cor, dash in (
        ("receita", "#4fd1a5", None),
        ("gasto", "#5aa9ff", None),
        ("atribuida", "#f0b45e", "4 3"),
    ):
        pts = [xy(i, r[key]) for i, r in enumerate(rows)]
        serie = {"key": key, "cor": cor, "path": _path(pts)}
        if dash:
            serie["dash"] = dash
        if key == "receita":
            base = mt + plot_h
            serie["area"] = (
                serie["path"]
                + f" L {pts[-1][0]:.1f} {base:.1f} L {pts[0][0]:.1f} {base:.1f} Z"
            )
        series.append(serie)

    # grade horizontal + rótulos do eixo Y (4 faixas)
    grid = []
    for i in range(5):
        v = vmax * i / 4
        _, y = xy(0, v)
        grid.append({"y": round(y, 1), "label": _compact(v), "zero": i == 0})

    # rótulos do eixo X, no máximo 8 para não sobrepor
    salto = max(1, round(n / 8))
    xlabels = []
    for i, r in enumerate(rows):
        if i % salto and i != n - 1:
            continue
        x, _ = xy(i, 0)
        xlabels.append({"x": round(x, 1), "label": f"{r['day'][8:10]}/{r['day'][5:7]}"})

    # pontos com tooltip: um círculo por dia em cada série relevante
    pontos = []
    for i, r in enumerate(rows):
        x, y = xy(i, r["receita"])
        roa = (r["receita"] / r["gasto"]) if r["gasto"] else None
        tip = (
            f"{r['day'][8:10]}/{r['day'][5:7]}/{r['day'][:4]}\n"
            f"Receita: R$ {r['receita']:.2f}\n"
            f"Ads: R$ {r['gasto']:.2f}\n"
            f"Atribuída: R$ {r['atribuida']:.2f}"
            + (f"\nROA: {roa:.2f}x" if roa else "\nROA: —")
        )
        pontos.append(
            {"x": round(x, 1), "y": round(y, 1), "tip": tip, "day": r["day"]}
        )

    vazio = [r for r in rows if not r["receita"]]
    # o dia corrente entra no desenho, mas fica fora da média e do pico: ele
    # ainda está coletando e afundaria os dois números
    fechados = [r for r in rows if r["day"] < hoje] or rows
    stats = {
        "dias": n,
        "media": sum(r["receita"] for r in fechados) / len(fechados),
        "pico": max(fechados, key=lambda r: r["receita"]),
        "pico_gasto": max(fechados, key=lambda r: r["gasto"]),
        "sem_venda": len(vazio),
        "unidades": sum(r["unidades"] for r in fechados),
    }
    # marca onde começa o dia ainda aberto, para a queda no fim não ser lida
    # como colapso de receita
    parcial_x = None
    for i, r in enumerate(rows):
        if r["day"] >= hoje:
            parcial_x = round(xy(i, 0)[0], 1)
            break
    return {
        "width": width,
        "height": height,
        "plot": {"ml": ml, "mr": mr, "mt": mt, "mb": mb},
        "series": series,
        "grid": grid,
        "xlabels": xlabels,
        "pontos": pontos,
        "stats": stats,
        "vmax": vmax,
        "parcial_x": parcial_x,
        "hoje": hoje,
    }


def site_age_minutes(info):
    """Minutos desde a última coleta do site (datetime('now') é UTC)."""
    if not info:
        return None
    try:
        stamp = datetime.strptime(info["fetched_at"], "%Y-%m-%d %H:%M:%S")
    except (KeyError, TypeError, ValueError):
        return None
    stamp = stamp.replace(tzinfo=timezone.utc)
    return max(0, int((datetime.now(timezone.utc) - stamp).total_seconds() // 60))


def ultima_atualizacao(sync_info, site_info):
    """Quando os dados foram buscados pela última vez, no fuso local.

    `ran_at`/`fetched_at` vêm do SQLite em UTC; mostrar UTC num painel que
    decide horário comercial só confunde. Pega o mais recente dos dois.
    """
    marcas = []
    for chave, info in (("ran_at", sync_info), ("fetched_at", site_info)):
        if not info or not info.get(chave):
            continue
        try:
            marcas.append(
                datetime.strptime(info[chave], "%Y-%m-%d %H:%M:%S").replace(
                    tzinfo=timezone.utc
                )
            )
        except (TypeError, ValueError):
            continue
    if not marcas:
        return None
    local = max(marcas).astimezone(timezone(timedelta(hours=-3)))
    return local.strftime("%d/%m às %H:%M")


@app.errorhandler(500)
def _erro(exc):
    """500 sem log é impossível de diagnosticar pelo navegador."""
    app.logger.exception("falha ao renderizar o painel")
    return (
        "<h1>Erro ao montar o painel</h1>"
        "<p>Veja o terminal do servidor para o traceback.</p>",
        500,
    )


@app.route("/")
def index():
    conn = db.connect()
    dmin, dmax = queries.dates_bounds(conn)
    today = date.today()
    default_to = _parse(dmax, today) or today
    default_from = default_to - timedelta(days=29)

    preset = request.args.get("preset")
    # sem parâmetro nenhum: abre no padrão em vez de cair em "Custom", para o
    # dropdown refletir a janela que a página está realmente mostrando
    if not preset and not (request.args.get("from") or request.args.get("to")):
        preset = PRESET_PADRAO
    faixa = preset_range(preset, today, dmin, default_to) if preset in PRESETS else None
    if faixa:
        start, to = faixa
    else:
        preset = None
        start = _parse(request.args.get("from"), default_from)
        to = _parse(request.args.get("to"), default_to)
    if start > to:
        start, to = to, start

    de, ate = start.isoformat(), to.isoformat()
    tot = queries.totals(conn, de, ate)
    dias = queries.daily(conn, de, ate)
    produtos = queries.by_product(conn, de, ate)
    campanhas = queries.campaigns(conn, de, ate)
    cat = queries.catalog_stats(conn, de, ate)
    parados = queries.idle_products(conn, de, ate)
    sync_info = queries.last_sync(conn)
    site_info = queries.site_sync(conn)
    span = sync.open_span(conn)
    ajustes = queries.adjustments(conn, de, ate)
    dias_ajustados = queries.adjusted_days(conn, de, ate)
    conn.close()

    cron = list(reversed(dias))
    chart = build_chart(cron, hoje=today.isoformat())

    roas = tot["roas_site"]
    return render_template(
        "index.html",
        tot=tot,
        dias=dias,
        produtos=produtos,
        campanhas=campanhas,
        cat=cat,
        parados=parados,
        chart=chart,
        de=de,
        ate=ate,
        preset=preset,
        presets=PRESETS,
        sync_info=sync_info,
        site_info=site_info,
        site_age=site_age_minutes(site_info),
        span=span,
        atualizado=ultima_atualizacao(sync_info, site_info),
        # painéis escondidos a pedido; religar é só virar a flag
        mostrar_parados=False,
        mostrar_campanhas=False,
        ajustes=ajustes,
        dias_ajustados=dias_ajustados,
        roas=roas,
        dmin=dmin,
        dmax=dmax,
        hoje=date.today().isoformat(),
    )


@app.route("/vinculos")
def vinculos():
    conn = db.connect()
    ents = queries.entities(conn)
    prods = queries.products(conn)
    conn.close()
    grupos = {}
    for e in ents:
        grupos.setdefault(e["campaign_name"] or "(sem campanha)", []).append(e)
    ordem = {"campaign": 0, "ad_group": 1, "ad": 2}
    for lista in grupos.values():
        lista.sort(key=lambda x: (ordem.get(x["level"], 9), x["name"] or ""))
    return render_template(
        "vinculos.html", grupos=grupos, prods=prods, total=len(ents),
        sem_produto=sum(1 for e in ents if not e["product_slug"]),
    )


@app.route("/vinculos", methods=["POST"])
def save_vinculos():
    conn = db.connect()
    for key, value in request.form.items():
        if not key.startswith("ent:"):
            continue
        entity_id = key[4:]
        slug = value or None
        if slug and not conn.execute(
            "SELECT 1 FROM products WHERE slug=?", (slug,)
        ).fetchone():
            continue
        conn.execute(
            """UPDATE ad_entities SET product_slug=?, match_method='manual',
                      updated_at=datetime('now') WHERE entity_id=?""",
            (slug, entity_id),
        )
    conn.commit()
    conn.close()
    return redirect(url_for("vinculos"))


@app.route("/sync", methods=["POST"])
def run_sync():
    """Revisa os dados: receita do site (webhook) + entrega do Ads.

    Recomeça do primeiro dia ainda aberto (o seguinte ao último fechado), então
    um painel parado há duas semanas volta inteiro de uma vez, e um clique de
    madrugada ainda recarrega o dia anterior. A receita do site é consultada
    dia a dia (o endpoint não tem intervalo) e substitui o CSV daquele dia.
    """
    hoje = date.today()
    conn = db.init()
    since = request.form.get("since") or sync.default_since(conn, hoje)
    until = request.form.get("until") or hoje.isoformat()
    force = request.form.get("force") == "1"
    msg, erro, aviso = None, None, None

    try:
        site = sync.import_site_revenue(conn, hoje)
        partes = []
        if site["days"]:
            partes.append(f"site: {len(site['days'])} dia(s), {site['rows']} linhas")
        if site["pending"]:
            partes.append(f"{site['pending']} dia(s) do site ficaram para o próximo clique")
        if site["unknown"]:
            partes.append("fora do catálogo (ignorados): " + ", ".join(site["unknown"][:4]))
        if site["errors"]:
            aviso = "site: " + "; ".join(site["errors"][:2])
        site_msg = " · ".join(partes)
    except Exception as exc:  # noqa: BLE001 - webhook fora do ar não derruba o Ads
        site_msg = None
        aviso = f"site falhou: {exc}"
        app.logger.exception("sync do site inesperado")

    try:
        sync.import_sales(conn)
        rows, conv = sync.sync_ads(conn, since, until, force=force)
        ads_msg = f"Ads ok · {since} → {until} · {rows} linhas de entrega · {conv} de venda"
        msg = " · ".join(p for p in (site_msg, ads_msg) if p)
    except sync.ads_client.AdsError as exc:
        erro = f"sync falhou: {exc}"
        app.logger.warning(erro)
    except Exception as exc:  # noqa: BLE001 - erro de rede/banco não deve virar 500
        erro = f"sync falhou: {exc}"
        app.logger.exception("sync inesperado")
    finally:
        conn.close()
    q = {}
    if msg:
        q["sync"] = msg
    if erro:
        q["erro"] = erro
    if aviso:
        q["aviso"] = aviso
    return redirect(url_for("index", **q))


if __name__ == "__main__":
    conn = db.init()
    conn.close()
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 8737)), debug=False)
