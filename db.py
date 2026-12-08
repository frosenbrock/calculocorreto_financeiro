"""Banco SQLite do painel financeiro.

Três fatos independentes, ligados por chaves explícitas:

  products        catálogo: slug -> nome, preço de tabela
  sales           vendas do site por dia x produto (CSV de origem)
  ad_entities     campanhas / grupos / anúncios com o slug de produto que
                  cada um promove (o "link" pedido na spec)
  ad_daily        entrega diária por anúncio (gasto, impressões, cliques)
  ad_sales_daily  vendas ATRIBUÍDAS pelo OpenAI Ads por dia x anúncio

`ad_daily`/`ad_sales_daily` guardam o id do anúncio; o produto sai do mapa em
`ad_entities`. Isso mantém o gasto no grão em que a API entrega e deixa a
atribuição de produto auditável numa tabela só.

Rodar `python db.py` cria/atualiza o schema e imprime o resumo.
"""

import json
import os
import sqlite3

HERE = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.environ.get("FINANCE_DB", os.path.join(HERE, "financeiro.db"))

SCHEMA = """
CREATE TABLE IF NOT EXISTS products (
    slug         TEXT PRIMARY KEY,
    name         TEXT NOT NULL,
    list_price   REAL,
    kind         TEXT DEFAULT 'tool',      -- tool | free | legacy
    active       INTEGER NOT NULL DEFAULT 1,
    notes        TEXT
);

CREATE TABLE IF NOT EXISTS sales (
    id           INTEGER PRIMARY KEY,
    day          TEXT NOT NULL,            -- ISO YYYY-MM-DD
    product_slug TEXT NOT NULL REFERENCES products(slug),
    units        INTEGER NOT NULL DEFAULT 0,
    revenue      REAL NOT NULL DEFAULT 0,
    source       TEXT NOT NULL DEFAULT 'csv'
);
CREATE INDEX IF NOT EXISTS idx_sales_day ON sales(day);
CREATE UNIQUE INDEX IF NOT EXISTS uq_sales ON sales(day, product_slug, source);

CREATE TABLE IF NOT EXISTS ad_entities (
    entity_id    TEXT PRIMARY KEY,         -- ad_ / adgrp_ / cmpn_
    level        TEXT NOT NULL,            -- campaign | ad_group | ad
    name         TEXT,
    parent_id    TEXT,
    campaign_id  TEXT,
    campaign_name TEXT,
    product_slug TEXT REFERENCES products(slug),
    match_method TEXT,                     -- campaign_name | ad_group_name | manual
    updated_at   TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_ad_entities_product ON ad_entities(product_slug);

CREATE TABLE IF NOT EXISTS ad_daily (
    day          TEXT NOT NULL,
    ad_id        TEXT NOT NULL,
    ad_name      TEXT,
    ad_group_id  TEXT,
    ad_group_name TEXT,
    campaign_id  TEXT,
    campaign_name TEXT,
    impressions  INTEGER NOT NULL DEFAULT 0,
    clicks       INTEGER NOT NULL DEFAULT 0,
    spend        REAL NOT NULL DEFAULT 0,
    PRIMARY KEY (day, ad_id)
);
CREATE INDEX IF NOT EXISTS idx_ad_daily_day ON ad_daily(day);

CREATE TABLE IF NOT EXISTS ad_sales_daily (
    day          TEXT NOT NULL,
    ad_id        TEXT NOT NULL,
    conversions  INTEGER NOT NULL DEFAULT 0,
    attributed_sales REAL NOT NULL DEFAULT 0,
    PRIMARY KEY (day, ad_id)
);

-- histórico de sobrescrita: cada sync grava aqui o valor que estava no banco
-- antes de ser substituído, para o caso de a API devolver dado pior
CREATE TABLE IF NOT EXISTS ad_daily_history (
    id           INTEGER PRIMARY KEY,
    day          TEXT NOT NULL,
    ad_id        TEXT NOT NULL,
    spend        REAL,
    impressions  INTEGER,
    clicks       INTEGER,
    replaced_at  TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_adh_day ON ad_daily_history(day);

-- um dia de Ads só é "fechado" quando a API devolve o mesmo valor em dois
-- syncs seguidos já dentro de D+1 (o dado do dia corrente chega incompleto)
CREATE TABLE IF NOT EXISTS ad_day_status (
    day        TEXT PRIMARY KEY,
    checks     INTEGER NOT NULL DEFAULT 0,
    stable     INTEGER NOT NULL DEFAULT 0,
    finalized  INTEGER NOT NULL DEFAULT 0,
    last_spend REAL,
    updated_at TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS sync_log (
    id           INTEGER PRIMARY KEY,
    ran_at       TEXT DEFAULT (datetime('now')),
    since        TEXT,
    until        TEXT,
    rows_delivery INTEGER,
    rows_sales   INTEGER,
    note         TEXT
);

-- coleta do webhook do site: uma linha por dia já puxado (a fonte oficial)
CREATE TABLE IF NOT EXISTS site_day_status (
    day        TEXT PRIMARY KEY,
    as_of      TEXT,                       -- horário do corte informado pelo site
    fetched_at TEXT DEFAULT (datetime('now')),
    total      REAL,
    sales      INTEGER,
    paywalls   INTEGER,
    checkouts  INTEGER,
    conversion REAL,
    closed     INTEGER NOT NULL DEFAULT 0  -- corte já é depois da meia-noite
);

-- receita efetiva: dia coletado do site manda; o CSV cobre só o que falta
-- correções pontuais sobre a fonte automática (webhook/CSV): um pagamento
-- duplicado, um estorno, uma venda que o extrato não viu. Nunca se edita a
-- linha original, só se registra o delta com motivo.
CREATE TABLE IF NOT EXISTS sales_adjustments (
    id           INTEGER PRIMARY KEY,
    day          TEXT NOT NULL,
    product_slug TEXT NOT NULL REFERENCES products(slug),
    units_delta  INTEGER NOT NULL DEFAULT 0,
    revenue_delta REAL NOT NULL DEFAULT 0,
    note         TEXT,
    created_at   TEXT DEFAULT (datetime('now')),
    UNIQUE(day, product_slug)
);

DROP VIEW IF EXISTS sales_effective;
CREATE VIEW sales_effective AS
WITH base AS (
    SELECT day, product_slug, units, revenue, 'site' AS source
    FROM sales WHERE source = 'site'
    UNION ALL
    SELECT c.day, c.product_slug, c.units, c.revenue, 'csv'
    FROM sales c
    WHERE c.source = 'csv'
      AND NOT EXISTS (
          SELECT 1 FROM sales s WHERE s.day = c.day AND s.source = 'site'
      )
), adj AS (
    SELECT day, product_slug, SUM(units_delta) du, SUM(revenue_delta) dr
    FROM sales_adjustments GROUP BY day, product_slug
)
SELECT b.day, b.product_slug,
       b.units + COALESCE(a.du, 0) AS units,
       ROUND(b.revenue + COALESCE(a.dr, 0), 2) AS revenue,
       b.source
FROM base b
LEFT JOIN adj a ON a.day = b.day AND a.product_slug = b.product_slug
WHERE b.units + COALESCE(a.du, 0) <> 0
   OR b.revenue + COALESCE(a.dr, 0) <> 0;
"""

# slug usado nas páginas do site -> preço de tabela observado nas vendas
PRODUCTS = [
    ("acordo-parcelamento-divida", "Acordo de Parcelamento de Dívida", None, "tool"),
    ("aviso-previo", "Aviso Prévio", None, "tool"),
    ("calculadora-horas", "Calculadora de Horas", 3.90, "tool"),
    ("calculo-rescisao", "Cálculo de Rescisão", 8.90, "tool"),
    ("carta-oposicao", "Carta de Oposição", 0.00, "free"),
    ("contrato-aluguel", "Contrato de Aluguel", 12.90, "tool"),
    ("contrato-comodato-imovel", "Contrato de Comodato de Imóvel", None, "tool"),
    ("contrato-emprestimo", "Contrato de Empréstimo", None, "tool"),
    ("contrato-servicos", "Contrato de Prestação de Serviços", None, "tool"),
    ("contrato-veiculo", "Contrato de Veículo", None, "tool"),
    ("curriculo-simples", "Currículo Simples", 0.00, "free"),
    ("declaracao-antecedentes", "Declaração de Antecedentes", None, "tool"),
    ("declaracao-ausencia-debitos", "Declaração de Ausência de Débitos", None, "tool"),
    ("declaracao-dependencia", "Declaração de Dependência", None, "tool"),
    ("declaracao-dependencia-plano-saude", "Declaração de Dependência (Plano de Saúde)", None, "tool"),
    ("declaracao-homonimia", "Declaração de Homonímia", None, "tool"),
    ("declaracao-nao-vinculo", "Declaração de Não Vínculo", None, "tool"),
    ("declaracao-pobreza", "Declaração de Pobreza", None, "tool"),
    ("declaracao-quitacao", "Declaração de Quitação", None, "tool"),
    ("declaracao-renda", "Declaração de Renda", 4.90, "tool"),
    ("declaracao-residencia", "Declaração de Residência", 7.90, "tool"),
    ("declaracao-trabalho", "Declaração de Trabalho", None, "tool"),
    ("declaracao-uniao-estavel", "Declaração de União Estável", 7.90, "tool"),
    ("declaracao-veracidade", "Declaração de Veracidade", None, "tool"),
    ("declaracao-vida", "Declaração de Vida", None, "tool"),
    ("distrato-contrato-aluguel", "Distrato de Contrato de Aluguel", None, "tool"),
    ("folha-ponto", "Folha de Ponto", 4.90, "tool"),
    ("laudo-vistoria-imovel", "Laudo de Vistoria de Imóvel", None, "tool"),
    ("nota-promissoria", "Nota Promissória", None, "tool"),
    ("notificacao-desocupacao", "Notificação de Desocupação", 4.90, "tool"),
    ("notificacao-divida", "Notificação de Dívida", None, "tool"),
    ("orcamento-proposta-comercial", "Orçamento / Proposta Comercial", None, "tool"),
    ("procuracao-inss", "Procuração INSS", None, "tool"),
    ("procuracao-particular", "Procuração Particular", 7.90, "tool"),
    ("recibo-aluguel", "Recibo de Aluguel", None, "tool"),
    ("recibo-rpa", "Recibo de RPA", 4.90, "tool"),
    ("recibo-simples", "Recibo Simples", 5.90, "tool"),
    ("somar-horas", "Somar Horas", None, "tool"),
    ("termo-entrega-chaves", "Termo de Entrega de Chaves", None, "tool"),
    # fora da lista atual do site, mas com venda registrada no CSV: mantido para
    # a receita histórica não sumir do painel
    ("credit-pack-3", "Credit Pack 3 (descontinuado)", 12.90, "legacy"),
    ("credit-pack-5", "Credit Pack 5 (descontinuado)", 17.90, "legacy"),
]

# nome da campanha/grupo no Ads -> slug. `{campaign_id}` no template de URL
# significa que a campanha não fixa um produto e a atribuição precisa vir do
# nome do grupo/anúncio.
MANUAL_MAP = {
    "recibos": "recibo-simples",           # campanha cobre rpa + simples
    "rescisao-outras": "calculo-rescisao",
    "distrato-aluguel": "contrato-aluguel",
    "aviso-previo": "notificacao-desocupacao",
    "folha-de-ponto": "folha-ponto",
    "declaracao-uniao": "declaracao-uniao-estavel",
}


def connect(path=None):
    conn = sqlite3.connect(path or DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def _migrate(conn):
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(products)")}
    if "active" not in cols:
        conn.execute("ALTER TABLE products ADD COLUMN active INTEGER NOT NULL DEFAULT 1")
    site_cols = {r["name"] for r in conn.execute("PRAGMA table_info(site_day_status)")}
    if site_cols and "closed" not in site_cols:
        conn.execute(
            "ALTER TABLE site_day_status ADD COLUMN closed INTEGER NOT NULL DEFAULT 0"
        )
    conn.commit()


def init(path=None):
    conn = connect(path)
    conn.executescript(SCHEMA)
    _migrate(conn)
    conn.executemany(
        """INSERT INTO products(slug, name, list_price, kind, active)
           VALUES (?,?,?,?, CASE WHEN ?='legacy' THEN 0 ELSE 1 END)
           ON CONFLICT(slug) DO UPDATE SET name=excluded.name,
             list_price=excluded.list_price, kind=excluded.kind,
             active=excluded.active""",
        [p + (p[3],) for p in PRODUCTS],
    )
    conn.commit()
    return conn


def summary(conn):
    q = lambda sql: conn.execute(sql).fetchone()[0]
    return {
        "produtos": q("SELECT COUNT(*) FROM products"),
        "vendas": q("SELECT COUNT(*) FROM sales"),
        "entidades_ads": q("SELECT COUNT(*) FROM ad_entities"),
        "linhas_gasto": q("SELECT COUNT(*) FROM ad_daily"),
        "linhas_venda_ads": q("SELECT COUNT(*) FROM ad_sales_daily"),
        "dias": q("SELECT COUNT(DISTINCT day) FROM sales"),
    }


if __name__ == "__main__":
    c = init()
    print(json.dumps(summary(c), indent=1, ensure_ascii=False))
