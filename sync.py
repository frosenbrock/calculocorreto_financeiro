"""Sincronização: CSV de vendas -> SQLite, OpenAI Ads -> SQLite.

Uso:
    python sync.py                 # vendas do CSV + ads desde 2026-10-01
    python sync.py --since 2026-11-01 --until 2026-12-07
    python sync.py --skip-ads      # só o CSV

O CSV tem `date,product,sales,value` no formato DD-MM-YYYY. `sales` é a
quantidade vendida no dia e `value` a receita daquele dia para o produto.

O mapeamento anúncio -> produto fica em `ad_entities`. A ordem de resolução é
grupo de anúncio, depois campanha, porque a campanha `recibos` cobre dois
produtos e só o grupo desempata.
"""

import argparse
import csv
import json
import os
import sqlite3
import subprocess
import sys
import time as _time
from datetime import date, datetime, time, timedelta

import ads_client
import db

HERE = os.path.dirname(os.path.abspath(__file__))
CSV_PADRAO = os.path.join(HERE, "data", "vendas.csv")

# O webhook do site responde um dia por requisição e aceita 2/min por IP.
# Usamos o script do fr-ops, que já resolve token, URL e o 429.
REVENUE_SCRIPT = os.environ.get(
    "REVENUE_SCRIPT", "/home/frosenbrock/fr-ops/revenue_calculocorreto.py"
)
# O fr-ops roda no python do sistema (tem `requests`); o venv do painel não tem.
REVENUE_PYTHON = os.environ.get("REVENUE_PYTHON", "python3")
SITE_PAUSE = float(os.environ.get("SITE_PAUSE", "31"))
SITE_MAX_DAYS = int(os.environ.get("SITE_MAX_DAYS", "5"))

# grupo de anúncio -> slug do produto
AD_GROUP_MAP = {
    "adg-calculo-rescisao": ("calculo-rescisao", "ad_group_name"),
    "ad-rescisao-outros": ("calculo-rescisao", "ad_group_name"),
    "adg-contrato-aluguel": ("contrato-aluguel", "ad_group_name"),
    "adg-declaracao-renda": ("declaracao-renda", "ad_group_name"),
    "adg-comprovante-residencia": ("declaracao-residencia", "ad_group_name"),
    "adg-declaracao-residencia": ("declaracao-residencia", "ad_group_name"),
    "adg-declaracao-uniao": ("declaracao-uniao-estavel", "ad_group_name"),
    "adg-folha-de-ponto": ("folha-ponto", "ad_group_name"),
    "adg-procuracao-particular": ("procuracao-particular", "ad_group_name"),
    "adg-procuracao-detran": ("procuracao-particular", "ad_group_name"),
    "ad-recibo-rpa": ("recibo-rpa", "ad_group_name"),
    "adg-recibo-rpa": ("recibo-rpa", "ad_group_name"),
    "adg-recibo-simples": ("recibo-simples", "ad_group_name"),
    "adg-distrato-aluguel": ("distrato-contrato-aluguel", "proxy"),
    "adg-aviso-previo": ("aviso-previo", "ad_group_name"),
}

CAMPAIGN_MAP = {
    "calculo-rescisao": ("calculo-rescisao", "campaign_name"),
    "contrato-aluguel": ("contrato-aluguel", "campaign_name"),
    "declaracao-renda": ("declaracao-renda", "campaign_name"),
    "declaracao-residencia": ("declaracao-residencia", "campaign_name"),
    "declaracao-uniao": ("declaracao-uniao-estavel", "campaign_name"),
    "procuracao-particular": ("procuracao-particular", "campaign_name"),
    "recibo-rpa": ("recibo-rpa", "campaign_name"),
    "folha-de-ponto": ("folha-ponto", "campaign_name"),
    "recibos": ("recibo-simples", "campaign_name"),
    "distrato-aluguel": ("distrato-contrato-aluguel", "proxy"),
    "aviso-previo": ("aviso-previo", "campaign_name"),
    "rescisao-outras": ("calculo-rescisao", "proxy"),
}


def resolve_product(ad_group_name, campaign_name):
    hit = AD_GROUP_MAP.get((ad_group_name or "").strip())
    if hit:
        return hit
    hit = CAMPAIGN_MAP.get((campaign_name or "").strip())
    if hit:
        return hit
    return (None, None)


def parse_day(s):
    for fmt in ("%d-%m-%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(s.strip(), fmt).date().isoformat()
        except ValueError:
            continue
    raise ValueError(f"data inválida no CSV: {s!r}")


def import_sales(conn, path=CSV_PADRAO):
    if not os.path.exists(path):
        raise SystemExit(f"CSV não encontrado: {path}")
    known = {r["slug"] for r in conn.execute("SELECT slug FROM products")}
    rows, skipped = [], []
    with open(path, newline="", encoding="utf-8") as fh:
        for raw in csv.DictReader(fh):
            day = parse_day(raw["date"])
            slug = raw["product"].strip()
            if slug not in known:
                skipped.append(slug)
                continue
            rows.append((day, slug, int(float(raw["sales"] or 0)), round(float(raw["value"] or 0), 2)))
    conn.executemany(
        """INSERT INTO sales(day, product_slug, units, revenue, source)
           VALUES (?,?,?,?, 'csv')
           ON CONFLICT(day, product_slug, source) DO UPDATE SET
             units=excluded.units, revenue=excluded.revenue""",
        rows,
    )
    conn.commit()
    if skipped:
        print(f"  ! produtos fora do catálogo (ignorados): {sorted(set(skipped))}")
    print(f"  vendas: {len(rows)} linhas, {len({r[0] for r in rows})} dias")
    return len(rows)


class SiteError(RuntimeError):
    """Falha ao consultar o webhook do site."""


def fetch_site_day(day):
    """Consulta um dia no webhook do site usando o script do fr-ops."""
    proc = subprocess.run(
        [REVENUE_PYTHON, REVENUE_SCRIPT, "--date", day, "--json"],
        capture_output=True,
        text=True,
        timeout=90,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip().splitlines()
        raise SiteError(detail[-1] if detail else f"script saiu com {proc.returncode}")
    try:
        return json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise SiteError(f"resposta inválida do webhook: {exc}") from exc


def import_site_day(conn, data):
    """Grava um dia coletado do site, substituindo o que o CSV tinha do dia."""
    day = data["date"]
    known = {r["slug"] for r in conn.execute("SELECT slug FROM products")}
    rows, skipped = [], []
    for product in data.get("products") or []:
        slug = (product.get("slug") or "").strip()
        if slug not in known:
            skipped.append(slug or product.get("name") or "?")
            continue
        rows.append(
            (
                day,
                slug,
                int(product.get("count") or 0),
                round(float(product.get("amount") or 0), 2),
            )
        )

    conn.execute("DELETE FROM sales WHERE day = ? AND source = 'site'", (day,))
    conn.executemany(
        """INSERT INTO sales(day, product_slug, units, revenue, source)
           VALUES (?,?,?,?,'site')""",
        rows,
    )
    conn.execute(
        """INSERT INTO site_day_status(day, as_of, fetched_at, total, sales,
                                       paywalls, checkouts, conversion, closed)
           VALUES (?,?,datetime('now'),?,?,?,?,?,?)
           ON CONFLICT(day) DO UPDATE SET
             as_of=excluded.as_of, fetched_at=excluded.fetched_at,
             total=excluded.total, sales=excluded.sales,
             paywalls=excluded.paywalls, checkouts=excluded.checkouts,
             conversion=excluded.conversion, closed=excluded.closed""",
        (
            day,
            data.get("as_of"),
            float(data.get("total") or 0),
            int(data.get("sales") or 0),
            int(data.get("paywalls") or 0),
            int(data.get("checkouts") or 0),
            data.get("conversion_percent"),
            int(_snapshot_closed(data.get("as_of"), day)),
        ),
    )
    conn.commit()
    return len(rows), skipped


def _snapshot_closed(as_of, day):
    """O site só devolve o dia fechado a partir da meia-noite seguinte.

    `as_of` é o horário do corte, no fuso local (-03). Um corte às 22:17 do
    próprio dia ainda é provisório, mesmo que a coleta tenha acontecido 01:17
    UTC do dia seguinte — por isso a comparação é pela data local do corte, e
    nunca por `fetched_at`, que o SQLite grava em UTC.
    """
    if not as_of:
        return False
    try:
        corte = datetime.fromisoformat(as_of)
    except ValueError:
        return False
    return corte.date() > date.fromisoformat(day)


def site_days(conn, today=None, limit=None):
    """Dias que valem uma consulta agora, do mais recente para o mais antigo.

    - hoje sempre: o número cresce até a meia-noite;
    - ontem sempre: um clique às 00:30 ainda pega o dia anterior aberto;
    - dia já coletado mas com corte provisório volta para a fila;
    - dia nunca coletado também entra, até o limite de `SITE_MAX_DAYS`.
    """
    today = today or date.today()
    limit = limit or SITE_MAX_DAYS

    status = {
        r["day"]: r["as_of"]
        for r in conn.execute("SELECT day, as_of FROM site_day_status")
    }

    fila = [today.isoformat()]
    for dias_atras in range(1, limit):
        day = (today - timedelta(days=dias_atras)).isoformat()
        if day not in status or not _snapshot_closed(status[day], day):
            fila.append(day)

    return fila[:limit]


def import_site_revenue(conn, today=None, limit=None, pause=None):
    """Puxa do webhook os dias pendentes e grava em `sales` (fonte `site`)."""
    today = today or date.today()
    pause = SITE_PAUSE if pause is None else pause
    days = site_days(conn, today, limit)

    done, errors, unknown = [], [], set()
    total_rows = 0
    for idx, day in enumerate(days):
        if idx and pause:
            _time.sleep(pause)
        try:
            data = fetch_site_day(day)
        except SiteError as exc:
            errors.append(f"{day}: {exc}")
            if "429" in str(exc) or "limite" in str(exc).lower():
                break
            continue
        rows, skipped = import_site_day(conn, data)
        done.append(day)
        total_rows += rows
        unknown.update(s for s in skipped if s)

    if done:
        conn.execute(
            """INSERT INTO sync_log(since, until, rows_delivery, rows_sales, note)
               VALUES (?,?,?,?,?)""",
            (done[0], today.isoformat(), 0, total_rows, "site_webhook"),
        )
        conn.commit()

    return {
        "days": done,
        "rows": total_rows,
        "errors": errors,
        "unknown": sorted(unknown),
        "pending": len(days) - len(done),
    }


def _existing_delivery(conn, days):
    if not days:
        return {}
    marks = ",".join("?" * len(days))
    rows = conn.execute(
        f"SELECT day, ad_id, spend, impressions, clicks FROM ad_daily WHERE day IN ({marks})",
        list(days),
    ).fetchall()
    return {(r["day"], r["ad_id"]): dict(r) for r in rows}


def _finalized_days(conn):
    return {
        r["day"]
        for r in conn.execute("SELECT day FROM ad_day_status WHERE finalized = 1")
    }


def _write_delivery(conn, delivery, force=False):
    """Grava a entrega diária sem estragar o que já foi consolidado.

    Regras:
      - dia marcado como `finalized` não é sobrescrito (salvo `force`);
      - qualquer valor que seria substituído é copiado antes para
        `ad_daily_history`, então uma regravação ruim é rastreável e reversível;
      - dia corrente nunca finaliza: a API só fecha o número no dia seguinte.
    """
    today = date.today().isoformat()
    finalized = set() if force else _finalized_days(conn)
    days = {r["date"] for r in delivery}
    old = _existing_delivery(conn, days - finalized)

    changed, skipped = [], []
    for r in delivery:
        if r["date"] in finalized:
            skipped.append(r["date"])
            continue
        prev = old.get((r["date"], r["ad_id"]))
        if prev and (
            round(prev["spend"], 2) != round(r["spend"], 2)
            or prev["impressions"] != r["impressions"]
            or prev["clicks"] != r["clicks"]
        ):
            changed.append(prev)

    if changed:
        conn.executemany(
            """INSERT INTO ad_daily_history(day, ad_id, spend, impressions, clicks)
               VALUES (:day,:ad_id,:spend,:impressions,:clicks)""",
            changed,
        )

    rows = [r for r in delivery if r["date"] not in finalized]
    conn.executemany(
        """INSERT INTO ad_daily(day, ad_id, ad_name, ad_group_id, ad_group_name,
                               campaign_id, campaign_name, impressions, clicks, spend)
           VALUES (:date,:ad_id,:ad_name,:ad_group_id,:ad_group_name,
                   :campaign_id,:campaign_name,:impressions,:clicks,:spend)
           ON CONFLICT(day, ad_id) DO UPDATE SET
             impressions=excluded.impressions, clicks=excluded.clicks,
             spend=excluded.spend, ad_name=excluded.ad_name,
             ad_group_name=excluded.ad_group_name, campaign_name=excluded.campaign_name""",
        rows,
    )

    if changed:
        print(f"  correções absorvidas: {len(changed)} linhas (versão anterior guardada)")
    if skipped:
        print(f"  dias já fechados, não tocados: {', '.join(sorted(set(skipped)))}")
    _update_day_status(conn, days, today)
    return rows


def _update_day_status(conn, days, today):
    """Fecha um dia quando a API já consolidou ele de verdade.

    O Ads publica o gasto do dia em tempo real e só fecha o número no dia
    seguinte, por volta do meio-dia. Então:
      - dia de hoje nunca fecha;
      - dia de ontem só fecha depois das 12:00 de hoje;
      - e precisa vir igual à checagem anterior, senão é porque ainda mudou.
    """
    agora = datetime.now()
    for day in sorted(d for d in days if d < today):
        total = conn.execute(
            "SELECT ROUND(COALESCE(SUM(spend),0),2) FROM ad_daily WHERE day = ?", (day,)
        ).fetchone()[0]
        consolidado = agora >= datetime.combine(
            date.fromisoformat(day) + timedelta(days=1), time(12, 0)
        )
        row = conn.execute(
            "SELECT checks, last_spend, finalized FROM ad_day_status WHERE day = ?",
            (day,),
        ).fetchone()
        if row is None:
            conn.execute(
                "INSERT INTO ad_day_status(day, checks, stable, last_spend) VALUES (?,1,0,?)",
                (day, total),
            )
            continue
        if row["finalized"]:
            continue
        stable = row["last_spend"] == total
        finalized = 1 if (stable and consolidado) else 0
        conn.execute(
            """UPDATE ad_day_status SET checks=?, stable=?, finalized=?, last_spend=?,
                      updated_at=datetime('now') WHERE day=?""",
            (row["checks"] + 1, int(stable), finalized, total, day),
        )


def default_since(conn, today=None):
    """Primeiro dia que ainda pode mudar: o dia seguinte ao último fechado.

    Em vez de uma janela fixa, o sync começa onde a consolidação parou. Se o
    painel ficou duas semanas sem sync, são duas semanas de dias parciais que
    voltam de uma vez. E `today - 1` entra sempre: quem clica 00:30 ainda pega
    o dia anterior incompleto.
    """
    today = today or date.today()
    ontem = today - timedelta(days=1)

    row = conn.execute(
        "SELECT MAX(day) AS d FROM ad_day_status WHERE finalized = 1"
    ).fetchone()
    if row and row["d"]:
        since = date.fromisoformat(row["d"]) + timedelta(days=1)
    else:
        # sem nenhum dia fechado: recomeça do primeiro dia com dado no banco
        first = conn.execute("SELECT MIN(day) FROM ad_daily").fetchone()[0]
        since = date.fromisoformat(first) if first else today - timedelta(days=7)

    return min(since, ontem).isoformat()


def open_span(conn, today=None):
    """Quantos dias estão abertos e qual o gasto provisório deles."""
    de = default_since(conn, today)
    row = conn.execute(
        """SELECT COUNT(DISTINCT day), ROUND(COALESCE(SUM(spend),0),2)
           FROM ad_daily WHERE day >= ?""",
        (de,),
    ).fetchone()
    return {"desde": de, "dias": row[0] or 0, "gasto": row[1] or 0.0}


def sync_ads(conn, since, until, force=False):
    delivery = ads_client.fetch_delivery(since, until)
    print(f"  entrega: {len(delivery)} linhas de anúncio/dia")

    ad_ids, campaigns, groups, ads = set(), {}, {}, {}
    for r in delivery:
        if r["campaign_id"]:
            campaigns[r["campaign_id"]] = (r["campaign_name"], r["campaign_id"])
        if r["ad_group_id"]:
            groups[r["ad_group_id"]] = (r["ad_group_name"], r["campaign_id"], r["campaign_name"])
        if r["ad_id"]:
            ads[r["ad_id"]] = (
                r["ad_name"], r["ad_group_id"], r["ad_group_name"],
                r["campaign_id"], r["campaign_name"],
            )
            ad_ids.add(r["ad_id"])

    _write_delivery(conn, delivery, force)

    # mapa de entidades, do maior para o menor nível (produto herda do grupo)
    ent = []
    for cid, (cname, _) in campaigns.items():
        slug, method = resolve_product(None, cname)
        ent.append((cid, "campaign", cname, None, cid, cname, slug, method))
    for gid, (gname, cid, cname) in groups.items():
        slug, method = resolve_product(gname, cname)
        ent.append((gid, "ad_group", gname, cid, cid, cname, slug, method))
    for aid, (aname, gid, gname, cid, cname) in ads.items():
        slug, method = resolve_product(gname, cname)
        ent.append((aid, "ad", aname, gid, cid, cname, slug, method))
    conn.executemany(
        """INSERT INTO ad_entities(entity_id, level, name, parent_id, campaign_id,
                                   campaign_name, product_slug, match_method)
           VALUES (?,?,?,?,?,?,?,?)
           ON CONFLICT(entity_id) DO UPDATE SET
             name=excluded.name, parent_id=excluded.parent_id,
             campaign_id=excluded.campaign_id, campaign_name=excluded.campaign_name,
             -- vínculo editado à mão (/vinculos) não é sobrescrito pelo sync
             product_slug=CASE WHEN ad_entities.match_method = 'manual'
                               THEN ad_entities.product_slug
                               ELSE excluded.product_slug END,
             match_method=CASE WHEN ad_entities.match_method = 'manual'
                               THEN 'manual' ELSE excluded.match_method END,
             updated_at=datetime('now')""",
        ent,
    )

    conv = ads_client.fetch_conversions(since, until, ad_ids, level="ad")
    conv = [c for c in conv if c["date"]]
    conn.executemany(
        """INSERT INTO ad_sales_daily(day, ad_id, conversions, attributed_sales)
           VALUES (:date,:entity_id,:conversions,:sales)
           ON CONFLICT(day, ad_id) DO UPDATE SET
             conversions=excluded.conversions,
             attributed_sales=excluded.attributed_sales""",
        conv,
    )
    conn.execute(
        "INSERT INTO sync_log(since, until, rows_delivery, rows_sales, note) VALUES (?,?,?,?,?)",
        (since, until, len(delivery), len(conv), "openai_ads"),
    )
    conn.commit()
    print(f"  vendas atribuídas: {len(conv)} linhas; entidades: {len(ent)}")
    return len(delivery), len(conv)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--since", default=None,
                    help="default: D-2 (o Ads consolida o dia anterior ao meio-dia)")
    ap.add_argument("--until", default=None)
    ap.add_argument("--csv", default=CSV_PADRAO)
    ap.add_argument("--skip-ads", action="store_true")
    ap.add_argument("--skip-site", action="store_true",
                    help="não consulta o webhook do site")
    ap.add_argument("--force", action="store_true",
                    help="regrava até dias marcados como fechados")
    args = ap.parse_args()

    conn = db.init()
    until = args.until or date.today().isoformat()
    since = args.since or default_since(conn, date.fromisoformat(until))
    args.since, args.until = since, until
    print("CSV de vendas:")
    import_sales(conn, args.csv)
    if not args.skip_site:
        print("Webhook do site:")
        site = import_site_revenue(conn, date.fromisoformat(args.until))
        print(f"  {len(site['days'])} dia(s): {', '.join(site['days']) or '(nenhum)'}")
        for err in site["errors"]:
            print(f"  ! {err}", file=sys.stderr)
    if not args.skip_ads:
        print(f"OpenAI Ads {args.since}..{args.until}:")
        try:
            sync_ads(conn, args.since, args.until, force=args.force)
        except ads_client.AdsError as e:
            print(f"  ! falhou: {e}", file=sys.stderr)
            return 1
    print("resumo:", json.dumps(db.summary(conn), ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
