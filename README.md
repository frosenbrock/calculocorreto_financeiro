# Financeiro · calculocorreto

Painel Flask + SQLite que cruza **receita das vendas do site** (CSV) com
**investimento no OpenAI Ads**, no grão de dia e de anúncio, ligando cada
anúncio/grupo/campanha ao `slug` do produto vendido.

## Subir

```bash
cd financeiro
../.venv-finance/bin/python app.py       # porta 8737
PORT=9000 ../.venv-finance/bin/python app.py
```

Abre em http://127.0.0.1:8737/ (na rede local: `http://192.168.1.22:8737/`).

## Arquivos

| arquivo | papel |
|---|---|
| `db.py` | schema SQLite + catálogo de produtos; `python db.py` cria o banco |
| `ads_client.py` | leitura da API do OpenAI Ads (entrega diária + vendas atribuídas) |
| `sync.py` | importa `data/vendas.csv`, puxa o webhook do site e o Ads para o banco |
| `queries.py` | agregações do painel (sempre via view `sales_effective`) |
| `app.py` | rotas Flask (`/`, `/vinculos`, `/sync`) |
| `templates/` | painel e editor de vínculos |

## Modelo de dados

```
products        slug, nome, preço de tabela, tipo (tool|pack|free)
sales           dia x slug -> unidades e receita (fonte: CSV / site)
site_day_status dia coletado do webhook -> as_of, total, vendas, conversão
ad_entities     campanha / grupo / anúncio -> slug do produto (+ como casou)
ad_daily        dia x anúncio -> impressões, cliques, gasto
ad_sales_daily  dia x anúncio -> conversões e venda ATRIBUÍDA pelo Ads
sync_log        histórico de sincronizações
```

`ad_daily` guarda o id do anúncio (grão em que a API entrega); o produto sai do
vínculo em `ad_entities`. Assim o gasto nunca é duplicado e o vínculo pode ser
corrigido sem re-sincronizar.

## Receita do site (webhook)

O botão **Revisar os dados** (rodapé) faz duas coisas: consulta o webhook do
site e sincroniza o Ads. A receita do site é a fonte que fecha — o CSV serve
só de histórico.

- A consulta usa `revenue_calculocorreto.py` do `fr-ops`
  (`REVENUE_SCRIPT` para trocar o caminho, `REVENUE_PYTHON` para trocar o
  interpretador; o padrão é o `python3` do sistema, que tem `requests`).
- O endpoint responde **um dia por requisição** e aceita **2/min por IP**, então
  `sync.py` espera `SITE_PAUSE` (31 s) entre dias e puxa no máximo
  `SITE_MAX_DAYS` (5) por clique. O que sobrar fica para o próximo clique.
- Hoje é sempre relido (o número cresce até a meia-noite) e um dia coletado
  antes de fechar é relido depois, porque só a partir da meia-noite o site
  devolve o dia 100%.
- `sales_effective` (view) resolve a precedência: o dia coletado do site
  substitui as linhas do CSV daquele dia, produto por produto. Sem isso a
  receita apareceria dobrada.
- O diálogo mostra a hora da última coleta e o tempo decorrido enquanto roda.

```bash
python sync.py                 # CSV + site + Ads
python sync.py --skip-site     # só CSV + Ads
python sync.py --skip-ads      # CSV + site
```

## Histórico de vendas

`data/vendas.csv` cobre **03/03/2026 → hoje** (318 linhas, R$ 5.891,20 no
arquivo). De 10/10/2026 em diante a fonte preferida é o webhook do site; o CSV serve de
espinha dorsal para o período anterior, que o webhook não cobre. A view
`sales_effective` resolve isso sem duplicar: dia com dado de `site` ignora a
linha `csv` daquele dia. Por isso o total do painel pode ficar um pouco acima
do CSV — o webhook vê vendas que ainda não entraram no extrato.

O arquivo anterior (só out-dez) está em `data/vendas-ate-2026-12-07.bak.csv`.
Para reprocessar o histórico inteiro: `python3 sync.py --skip-ads`.

## Quando o dia do site volta fechado

O webhook devolve o dia **aberto** até a meia-noite: um corte às 22:17 de 07/12
trazia R$ 327,80 e o mesmo dia às 08:55 de 08/12 trouxe R$ 339,60. Por isso o
controle de pendência usa o **`as_of` (horário do corte, no fuso local)**, nunca
o `fetched_at` — que o SQLite grava em UTC e fazia um corte de 22:17 parecer
"do dia seguinte".

`site_days()` recoloca na fila qualquer dia cujo corte ainda seja do próprio
dia, além de hoje e ontem. Quando o corte já é depois da meia-noite, o dia é
gravado com `closed = 1` e sai da fila.

## Ajustes manuais de receita

O webhook conta **pagamento**, não venda fechada: um PIX duplicado, um checkout
que liberou acesso sem cobrar ou uma venda fora do extrato aparecem errados.
Em vez de editar a linha coletada (o próximo sync recria), registra-se um delta
com motivo em `sales_adjustments`, e a view `sales_effective` aplica.

```bash
python3 ajustes.py listar
python3 ajustes.py add 2026-12-07 recibo-simples --unidades -1 --valor -5.90 \
    --nota "webhook contou 3; pagos foram 2"
python3 ajustes.py rm 3
```

O dia corrigido ganha a etiqueta `ajustado` na tabela e o ajuste aparece num
bloco próprio no fim da página. O delta é somado ao mesmo dia/produto (rodar o
`add` duas vezes acumula), então corrija com o valor do erro, não com o total.

## Catálogo de produtos

`db.py` carrega a lista oficial do site (39 slugs). Produto com venda mas sem
campanha aparece normalmente; produto do catálogo sem venda e sem gasto no
período vai para o bloco **"No catálogo, sem movimento no período"**. Produto
que saiu do site mas tem receita histórica continua no banco com
`active = 0` (`credit-pack-3` hoje) para o total não sumir.

Ao adicionar/remover produto do site, edite `PRODUCTS` em `db.py` e rode
`python3 db.py` — o `init()` faz upsert e não apaga linhas existentes.

## Regras de leitura (importante)

- **Receita = vendas do site.** É a fonte que fecha. `Receita atribuída` e
  `Conversões` do Ads vêm com atraso (D+1 e às vezes mais) e aparecem como
  referência secundária, em cards menores.
- **ROA** = receita do site ÷ gasto em Ads. O ROAS por atribuição do próprio Ads
  aparece só na tabela de campanhas, para comparação.
- **Gasto também atrasa.** O dia corrente costuma aparecer incompleto; o total
  do período é o número confiável.
- **Número ausente vira `—`**, nunca zero — zero se lê como "rodou e não gastou".
- Vínculos `proxy` são declarados, não casados por nome: `adg-distrato-aluguel`
  → `distrato-contrato-aluguel` (o catálogo tem o slug específico) e as
  campanhas de `aviso-previo` → `aviso-previo` (antes caíam em
  `notificacao-desocupacao`, que é outro produto).

## Atualizar os dados e como o Ads consolida

O Ads entrega gasto/impressões do dia em tempo real, mas **fecha o número do dia
só no dia seguinte, por volta do meio-dia**. Conversões e venda atribuída vão
além disso (D+1, às vezes mais). Nada disso é sobrescrito às cegas:

```bash
python3 sync.py                        # CSV + Ads (desde o 1º dia aberto)
python3 sync.py --since 2026-12-01     # janela explícita
python3 sync.py --force                # regrava até dia já fechado
python3 sync.py --skip-ads             # só o CSV
```

**A janela é calculada, não fixa.** `sync.default_since()` acha o primeiro dia
que ainda pode mudar: o dia seguinte ao último `finalized`. Se o painel ficou
duas semanas parado, o próximo clique puxa duas semanas. Se você clicar 00:30,
o dia anterior entra — ele ainda não estava completo. O rodapé mostra o
intervalo e, quando acumula mais de 2 dias abertos, aparece uma faixa no topo
oferecendo atualização.

Regras implementadas em `_write_delivery` / `_update_day_status`:

1. **Dia corrente sempre é regravado.** É o único jeito de o número crescer ao
   longo do dia — e é por isso que ele aparece com etiqueta `parcial` no painel.
2. **Dia `finalized` não é tocado**, a menos que se passe `--force`. Um dia só
   finaliza quando (a) já passou das 12:00 do dia seguinte — a hora em que o Ads
   consolida — e (b) o total veio idêntico à checagem anterior.
3. **Toda sobrescrita é auditável.** O valor que seria substituído vai antes
   para `ad_daily_history` (dia, anúncio, spend/impressões/cliques anteriores).
4. **`--until` no futuro não inventa dia**: a API simplesmente não devolve.

Para conferir o que foi reescrito:

```sql
SELECT day, COUNT(*), SUM(spend) FROM ad_daily_history GROUP BY day ORDER BY day DESC;
```

## Vínculos anúncio → produto

`/vinculos` lista todas as entidades do Ads agrupadas por campanha com um select
de produto. Salvar grava `match_method='manual'`, e o sync passa a preservar
essa escolha (não sobrescreve com o casamento por nome).

O casamento automático usa **grupo de anúncio primeiro, campanha depois** —
a campanha `recibos` cobre `recibo-rpa` e `recibo-simples`, só o grupo desempata.

## Próximos passos combinados

- Trocar o CSV por outra fonte de vendas quando existir (o campo `source` em
  `sales` já separa as origens).
- Drill-down por dia → produto → anúncio.
