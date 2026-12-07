#!/usr/bin/env python3
"""Correções pontuais sobre a receita automática.

O webhook do site é a fonte da receita do dia corrente, mas ele conta pagamento,
não venda fechada: um PIX que caiu duas vezes ou um checkout que liberou acesso
sem cobrar aparece como venda. Em vez de editar a linha coletada (que o próximo
sync recria), registra-se um delta com motivo, e a view `sales_effective` aplica.

    python3 ajustes.py listar
    python3 ajustes.py add 2026-12-07 recibo-simples --unidades -1 --valor -5.90 \
        --nota "webhook contou 3; pagos foram 2"
    python3 ajustes.py rm 3
"""

import argparse
import sys

import db


def cmd_listar(args):
    conn = db.connect()
    rows = list(
        conn.execute(
            """SELECT a.id, a.day, a.product_slug, p.name, a.units_delta,
                      a.revenue_delta, a.note, a.created_at
               FROM sales_adjustments a
               LEFT JOIN products p ON p.slug = a.product_slug
               ORDER BY a.day DESC, a.id DESC"""
        )
    )
    if not rows:
        print("nenhum ajuste registrado")
        return 0
    for r in rows:
        sinal = "+" if r["units_delta"] >= 0 else ""
        print(
            f"#{r['id']}  {r['day']}  {r['product_slug']:24s} "
            f"{sinal}{r['units_delta']} un  {r['revenue_delta']:+8.2f}  {r['note'] or ''}"
        )
    return 0


def cmd_add(args):
    conn = db.init()
    if not conn.execute(
        "SELECT 1 FROM products WHERE slug = ?", (args.produto,)
    ).fetchone():
        print(f"produto desconhecido: {args.produto}", file=sys.stderr)
        return 2
    conn.execute(
        """INSERT INTO sales_adjustments(day, product_slug, units_delta, revenue_delta, note)
           VALUES (?,?,?,?,?)
           ON CONFLICT(day, product_slug) DO UPDATE SET
             units_delta = units_delta + excluded.units_delta,
             revenue_delta = revenue_delta + excluded.revenue_delta,
             note = COALESCE(excluded.note, note),
             created_at = datetime('now')""",
        (args.dia, args.produto, args.unidades, round(args.valor, 2), args.nota),
    )
    conn.commit()
    total = conn.execute(
        "SELECT ROUND(SUM(revenue),2), SUM(units) FROM sales_effective WHERE day = ?",
        (args.dia,),
    ).fetchone()
    print(f"ajuste gravado · {args.dia} agora soma R$ {total[0]:.2f} em {total[1]} vendas")
    return 0


def cmd_rm(args):
    conn = db.connect()
    conn.execute("DELETE FROM sales_adjustments WHERE id = ?", (args.id,))
    conn.commit()
    print(f"ajuste #{args.id} removido")
    return 0


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("listar", help="mostra os ajustes")
    p.set_defaults(func=cmd_listar)

    p = sub.add_parser("add", help="registra um ajuste")
    p.add_argument("dia", help="AAAA-MM-DD")
    p.add_argument("produto", help="slug do produto")
    p.add_argument("--unidades", type=int, default=0, help="delta de unidades (use negativo)")
    p.add_argument("--valor", type=float, default=0.0, help="delta de receita (use negativo)")
    p.add_argument("--nota", default=None)
    p.set_defaults(func=cmd_add)

    p = sub.add_parser("rm", help="remove um ajuste pelo id")
    p.add_argument("id", type=int)
    p.set_defaults(func=cmd_rm)

    args = ap.parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
