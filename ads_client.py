"""Camada de acesso ao OpenAI Ads (somente leitura).

Fala direto com api.ads.openai.com/v1 usando stdlib, reaproveitando as regras
que já doem na API (ver skill openai-ads-data):

- `time_ranges[]`/`fields[]` exigem sufixo de lista;
- respostas serializam chaves canônicas planas (`campaign.name` -> `campaign_name`);
- insights aceita limit 2000 e devolve `has_more`/`last_id` para paginar;
- conversões/vendas vêm do `POST /conversions/insights`, plano separado da entrega.

Diferença importante em relação à skill: as linhas diárias trazem
`start_time`/`end_time` (epochs) e não uma coluna `date`. O dia de veiculação é
`start_time` no timezone da conta.
"""

import datetime as dt
import json
import os
import urllib.error
import urllib.parse
import urllib.request
import zoneinfo

BASE = "https://api.ads.openai.com/v1"
TZ = "America/Sao_Paulo"
_TZ = zoneinfo.ZoneInfo(TZ)
UA = "calculocorreto-financeiro/1.0"

INSIGHT_FIELDS = (
    "ad.id,ad.name,ad_group.id,ad_group.name,campaign.id,campaign.name,"
    "impressions,clicks,spend,ctr,cpc"
)


class AdsError(RuntimeError):
    pass


def _key():
    k = os.environ.get("OPENAI_ADS_API_KEY")
    if not k:
        raise AdsError("OPENAI_ADS_API_KEY ausente no ambiente")
    return k


def _request(method, path, params=None, body=None):
    url = BASE + path
    if params:
        url += "?" + urllib.parse.urlencode(params, doseq=True)
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        url,
        data=data,
        method=method,
        headers={
            "Authorization": f"Bearer {_key()}",
            "Accept": "application/json",
            "Content-Type": "application/json",
            "User-Agent": UA,
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        detail = e.read().decode()[:600]
        raise AdsError(f"HTTP {e.code} em {method} {path}: {detail}") from None
    except urllib.error.URLError as e:
        raise AdsError(f"rede em {method} {path}: {e}") from None


def time_range(since, until):
    return json.dumps(
        {"type": "date_range", "since": since, "until": until, "timezone": TZ}
    )


def day_of(epoch):
    return dt.datetime.fromtimestamp(epoch, _TZ).date().isoformat()


def _paginate(path, params, limit=2000):
    out, after = [], None
    while True:
        p = list(params) + [("limit", str(limit))]
        if after:
            p.append(("after", after))
        d = _request("GET", path, p)
        out.extend(d.get("data") or [])
        if not d.get("has_more") or not d.get("last_id"):
            return out
        after = d["last_id"]


def fetch_delivery(since, until):
    """Entrega diária por anúncio (que carrega ad_group e campaign)."""
    params = [
        ("time_ranges[]", time_range(since, until)),
        ("aggregation_level", "ad"),
        ("time_granularity", "daily"),
    ]
    for f in INSIGHT_FIELDS.split(","):
        params.append(("fields[]", f.strip()))
    rows = _paginate("/ad_account/insights", params)
    out = []
    for r in rows:
        start = r.get("start_time")
        if not start:
            continue
        out.append(
            {
                "date": day_of(start),
                "ad_id": r.get("ad_id"),
                "ad_name": r.get("ad_name"),
                "ad_group_id": r.get("ad_group_id"),
                "ad_group_name": r.get("ad_group_name"),
                "campaign_id": r.get("campaign_id"),
                "campaign_name": r.get("campaign_name"),
                "impressions": r.get("impressions") or 0,
                "clicks": r.get("clicks") or 0,
                "spend": round(float(r.get("spend") or 0), 2),
            }
        )
    return out


def fetch_conversions(since, until, entity_ids, level="ad"):
    """Vendas atribuídas por entidade e por dia (`POST /conversions/insights`)."""
    ids = sorted({i for i in entity_ids if i})
    if not ids:
        return []
    # A API recusa mais de 2000 linhas por resposta ("Attribution reporting
    # exceeds 2000 rows"), e com daily x entidade isso estoura rápido: fatiar
    # por janela de dias e por bloco de ids.
    d0 = dt.date.fromisoformat(since)
    d1 = dt.date.fromisoformat(until)
    rows = []
    id_chunk = 40
    for i in range(0, len(ids), id_chunk):
        chunk = ids[i : i + id_chunk]
        max_days = max(1, 1800 // len(chunk))
        cur = d0
        while cur <= d1:
            end = min(d1, cur + dt.timedelta(days=max_days - 1))
            body = {
                "aggregation_level": level,
                "time_ranges": [time_range(cur.isoformat(), end.isoformat())],
                "time_granularity": "daily",
                "include_zero_rows": True,
                "group_by_entity": True,
                "entity_ids": chunk,
            }
            rows.extend(
                _request("POST", "/conversions/insights", body=body).get("data") or []
            )
            cur = end + dt.timedelta(days=1)
    out = []
    for r in rows:
        out.append(
            {
                "date": r.get("date"),
                "entity_id": r.get("entity_id"),
                "conversions": r.get("conversions") or 0,
                "sales": round(float(r.get("order_created_attributed_sales") or 0), 2),
            }
        )
    return out
