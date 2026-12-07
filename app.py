"""Painel financeiro do calculocorreto: receita do site x investimento em Ads.

Rodar:  python app.py            (porta 8737 por padrão)
        PORT=9000 python app.py
"""

import os
from datetime import date, datetime, timedelta, timezone

from flask import Flask, redirect, render_template, request, url_for

import db
import queries
import sync

app = Flask(__name__)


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

PRESETS = {
    "7": "Últimos 7 dias",
    "30": "Últimos 30 dias",
    "90": "Últimos 90 dias",
    "all": "Tudo",
}


def _parse(s, default):
    try:
        return datetime.strptime(s, "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return default


def sparkline(values, width=760, height=120, pad=6):
    if not values:
        return ""
    top = max(values) or 1
    n = len(values)
    step = (width - 2 * pad) / max(1, n - 1)
    pts = []
    for i, v in enumerate(values):
        x = pad + i * step
        y = height - pad - (v / top) * (height - 2 * pad)
        pts.append(f"{x:.1f},{y:.1f}")
    return " ".join(pts)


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


@app.route("/")
def index():
    conn = db.connect()
    dmin, dmax = queries.dates_bounds(conn)
    today = date.today()
    default_to = _parse(dmax, today) or today
    default_from = default_to - timedelta(days=29)

    preset = request.args.get("preset")
    if preset == "all":
        to = default_to
        start = _parse(dmin, default_from)
    elif preset in PRESETS:
        to = default_to
        start = to - timedelta(days=int(preset) - 1)
    else:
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
    chart = {
        "receita": sparkline([r["receita"] for r in cron]),
        "gasto": sparkline([r["gasto"] for r in cron]),
        "atribuida": sparkline([r["atribuida"] for r in cron]),
        "max": max([max(r["receita"], r["gasto"]) for r in cron], default=0),
        "dias": len(cron),
    }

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
