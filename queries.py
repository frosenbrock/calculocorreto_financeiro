"""Consultas agregadas do painel (SQLite puro, sem ORM)."""

import db


def dates_bounds(conn):
    row = conn.execute(
        """SELECT MIN(day), MAX(day) FROM
           (SELECT day FROM sales UNION SELECT day FROM ad_daily)"""
    ).fetchone()
    return row[0], row[1]


def totals(conn, de, ate):
    return dict(
        conn.execute(
            """
            WITH s AS (
                SELECT COALESCE(SUM(revenue),0) receita, COALESCE(SUM(units),0) unidades
                FROM sales_effective WHERE day BETWEEN ? AND ?
            ), a AS (
                SELECT COALESCE(SUM(spend),0) gasto, COALESCE(SUM(impressions),0) impressoes,
                       COALESCE(SUM(clicks),0) cliques
                FROM ad_daily WHERE day BETWEEN ? AND ?
            ), v AS (
                SELECT COALESCE(SUM(attributed_sales),0) atribuida,
                       COALESCE(SUM(conversions),0) conversoes
                FROM ad_sales_daily WHERE day BETWEEN ? AND ?
            )
            SELECT s.receita, s.unidades, a.gasto, a.impressoes, a.cliques,
                   v.atribuida, v.conversoes,
                   CASE WHEN a.gasto > 0 THEN s.receita / a.gasto END roas_site,
                   CASE WHEN a.gasto > 0 THEN v.atribuida / a.gasto END roas_ads,
                   CASE WHEN v.conversoes > 0 THEN a.gasto / v.conversoes END cpa
            FROM s, a, v
            """,
            (de, ate) * 3,
        ).fetchone()
    )


def daily(conn, de, ate):
    rows = conn.execute(
        """
        WITH s AS (
            SELECT day, SUM(revenue) receita, SUM(units) unidades
            FROM sales_effective WHERE day BETWEEN ? AND ? GROUP BY day
        ), a AS (
            SELECT day, SUM(spend) gasto, SUM(impressions) impressoes, SUM(clicks) cliques
            FROM ad_daily WHERE day BETWEEN ? AND ? GROUP BY day
        ), v AS (
            SELECT day, SUM(attributed_sales) atribuida, SUM(conversions) conversoes
            FROM ad_sales_daily WHERE day BETWEEN ? AND ? GROUP BY day
        )
        SELECT COALESCE(s.day, a.day) AS day,
               COALESCE(s.receita,0) receita, COALESCE(s.unidades,0) unidades,
               COALESCE(a.gasto,0) gasto, COALESCE(a.impressoes,0) impressoes,
               COALESCE(a.cliques,0) cliques,
               COALESCE(v.atribuida,0) atribuida, COALESCE(v.conversoes,0) conversoes
        FROM s FULL OUTER JOIN a ON a.day = s.day
        LEFT JOIN v ON v.day = COALESCE(s.day, a.day)
        WHERE COALESCE(s.day, a.day) IS NOT NULL
        ORDER BY day DESC
        """,
        (de, ate) * 3,
    ).fetchall()
    # O calendário vem de vendas + gasto; `ad_sales_daily` traz linha zerada por
    # entidade/dia (include_zero_rows) e não deve inventar dias no eixo.
    return [dict(r) for r in rows]


def by_product(conn, de, ate):
    rows = conn.execute(
        """
        WITH s AS (
            SELECT product_slug, SUM(revenue) receita, SUM(units) unidades
            FROM sales_effective WHERE day BETWEEN ? AND ? GROUP BY product_slug
        ), ad AS (
            SELECT e.product_slug, SUM(d.spend) gasto, SUM(d.impressions) impressoes
            FROM ad_daily d JOIN ad_entities e ON e.entity_id = d.ad_id
            WHERE d.day BETWEEN ? AND ? GROUP BY e.product_slug
        ), attributed AS (
            SELECT e.product_slug, SUM(v.attributed_sales) atribuida
            FROM ad_sales_daily v JOIN ad_entities e ON e.entity_id = v.ad_id
            WHERE v.day BETWEEN ? AND ? GROUP BY e.product_slug
        )
        SELECT p.slug, p.name, p.kind, p.active,
               COALESCE(s.receita,0) receita, COALESCE(s.unidades,0) unidades,
               COALESCE(ad.gasto,0) gasto, COALESCE(attributed.atribuida,0) atribuida,
               CASE WHEN COALESCE(ad.gasto,0) > 0
                    THEN COALESCE(s.receita,0) / ad.gasto END roas
        FROM products p
        LEFT JOIN s ON s.product_slug = p.slug
        LEFT JOIN ad ON ad.product_slug = p.slug
        LEFT JOIN attributed ON attributed.product_slug = p.slug
        WHERE COALESCE(s.receita,0) > 0 OR COALESCE(s.unidades,0) > 0
           OR COALESCE(ad.gasto,0) > 0
        ORDER BY receita DESC, p.name
        """,
        (de, ate) * 3,
    ).fetchall()
    return [dict(r) for r in rows]


def catalog_stats(conn, de, ate):
    """Cobertura do catálogo: quantos produtos ativos têm venda ou campanha."""
    return dict(
        conn.execute(
            """
            WITH s AS (
                SELECT DISTINCT product_slug FROM sales_effective WHERE day BETWEEN ? AND ?
            ), ad AS (
                SELECT DISTINCT e.product_slug
                FROM ad_daily d JOIN ad_entities e ON e.entity_id = d.ad_id
                WHERE d.day BETWEEN ? AND ?
            )
            SELECT
              (SELECT COUNT(*) FROM products WHERE active = 1) total,
              (SELECT COUNT(*) FROM products p WHERE p.active = 1 AND p.slug IN (SELECT product_slug FROM s)) com_venda,
              (SELECT COUNT(*) FROM products p WHERE p.active = 1 AND p.slug IN (SELECT product_slug FROM ad)) com_campanha,
              (SELECT COUNT(*) FROM products p WHERE p.active = 1
                 AND p.slug NOT IN (SELECT product_slug FROM s)
                 AND p.slug NOT IN (SELECT product_slug FROM ad)) sem_movimento
            """,
            (de, ate) * 2,
        ).fetchone()
    )


def idle_products(conn, de, ate):
    """Produtos ativos sem venda e sem gasto no período (catálogo parado)."""
    rows = conn.execute(
        """
        WITH s AS (
            SELECT product_slug FROM sales_effective WHERE day BETWEEN ? AND ?
        ), ad AS (
            SELECT DISTINCT e.product_slug
            FROM ad_daily d JOIN ad_entities e ON e.entity_id = d.ad_id
            WHERE d.day BETWEEN ? AND ?
        )
        SELECT p.slug, p.name
        FROM products p
        WHERE p.active = 1
          AND p.slug NOT IN (SELECT product_slug FROM s)
          AND p.slug NOT IN (SELECT product_slug FROM ad)
        ORDER BY p.name
        """,
        (de, ate) * 2,
    ).fetchall()
    return [dict(r) for r in rows]


def campaigns(conn, de, ate):
    rows = conn.execute(
        """
        SELECT d.campaign_name,
               GROUP_CONCAT(DISTINCT e.product_slug) produtos,
               SUM(d.spend) gasto, SUM(d.impressions) impressoes, SUM(d.clicks) cliques,
               SUM(COALESCE(v.attributed_sales,0)) atribuida
        FROM ad_daily d
        LEFT JOIN ad_entities e ON e.entity_id = d.ad_id
        LEFT JOIN ad_sales_daily v ON v.ad_id = d.ad_id AND v.day = d.day
        WHERE d.day BETWEEN ? AND ?
        GROUP BY d.campaign_name
        ORDER BY gasto DESC
        """,
        (de, ate),
    ).fetchall()
    return [dict(r) for r in rows]


def entities(conn):
    return [
        dict(r)
        for r in conn.execute(
            """SELECT entity_id, level, name, campaign_name, product_slug, match_method
               FROM ad_entities ORDER BY level DESC, name"""
        )
    ]


def products(conn):
    return [
        dict(r)
        for r in conn.execute(
            "SELECT * FROM products WHERE active = 1 ORDER BY name"
        )
    ]


def adjustments(conn, de=None, ate=None):
    sql = """SELECT a.id, a.day, a.product_slug, p.name, a.units_delta,
                    a.revenue_delta, a.note, a.created_at
             FROM sales_adjustments a
             LEFT JOIN products p ON p.slug = a.product_slug"""
    args = ()
    if de and ate:
        sql += " WHERE a.day BETWEEN ? AND ?"
        args = (de, ate)
    sql += " ORDER BY a.day DESC, a.id DESC"
    return [dict(r) for r in conn.execute(sql, args)]


def adjusted_days(conn, de, ate):
    return {
        r["day"]
        for r in conn.execute(
            "SELECT DISTINCT day FROM sales_adjustments WHERE day BETWEEN ? AND ?",
            (de, ate),
        )
    }


def last_sync(conn):
    row = conn.execute("SELECT * FROM sync_log ORDER BY id DESC LIMIT 1").fetchone()
    return dict(row) if row else None


def site_sync(conn):
    """Último dia coletado do webhook do site, para o rodapé e o diálogo."""
    row = conn.execute(
        """SELECT day, as_of, fetched_at, total, sales, paywalls, checkouts, conversion
           FROM site_day_status ORDER BY day DESC LIMIT 1"""
    ).fetchone()
    return dict(row) if row else None
