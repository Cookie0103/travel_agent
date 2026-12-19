"""输出只读 PostgreSQL 聚合查询，按服务端已发的住宿段计数。"""

from pathlib import Path


def issued_segments() -> str:
    """每张卡每个住宿段一行。保留未选择的段，无归因信息时不推测。"""
    picked = Path(__file__).with_name("ranked_hotel_selections.sql").read_text(encoding="utf-8")
    common, marker, _ = picked.partition("-- ranked-only")
    if not marker:
        raise ValueError("找不到共享的酒店选用归因查询")
    return f"""
{common},
panels AS (
    SELECT t.session_id, e.run_id, e.sequence, e.payload->'presentation'->'data' AS data,
           e.commerce_score->'selection'->'groups' AS policies,
           e.commerce_score->>'request_revision' AS receipt_revision
    FROM run_events e JOIN task_runs t ON t.id = e.run_id
    WHERE e.payload->>'kind' = 'presentation'
      AND e.payload->'presentation'->'data'->>'component' = 'hotel_comparison'
)
SELECT session_id, run_id, sequence, s->>'check_in' AS check_in, hotels,
       COALESCE(mode, 'unknown') AS data_mode, COALESCE(p->>'reason','unknown') AS reason,
       n IS NULL AS no_segment,
       COALESCE(p->>'reason' IN ('commercial_optimum','commercial_ranking')
                AND p->>'selected_jpy' IS NOT NULL AND p->>'baseline_jpy' IS NOT NULL
                AND hotels > 0, FALSE) AS commercial,
       CASE WHEN hotels > 0 AND p IS NOT NULL AND receipt_revision IS NOT NULL
            THEN EXISTS (
                SELECT 1 FROM picked x
                WHERE x.session_id = panels.session_id AND x.display_run_id = panels.run_id
                  AND x.display_sequence = panels.sequence
                  AND x.check_in = (s->>'check_in')::date AND x.check_out = (s->>'check_out')::date
            )
       END AS retained
FROM panels
LEFT JOIN LATERAL jsonb_array_elements(data->'segments') WITH ORDINALITY AS stays(s,n) ON TRUE
LEFT JOIN LATERAL (
    SELECT (jsonb_agg(item)->0) AS p FROM jsonb_array_elements(policies) AS entries(item)
    WHERE item->>'segment' = (n-1)::text HAVING count(*) = 1
) policy ON TRUE
CROSS JOIN LATERAL (
    SELECT count(DISTINCT c->>'hotel_id') AS hotels,
           CASE WHEN count(DISTINCT COALESCE(c->>'data_mode','unknown')) > 1 THEN 'mixed'
                ELSE min(c->>'data_mode') END AS mode
    FROM jsonb_array_elements(data->'cards') AS cards(c)
    WHERE (s->'evidence_ids') ? (c->>'evidence_id')
) inventory
"""


def report_sql() -> str:
    return f"""
SELECT data_mode, reason, count(*) FILTER (WHERE no_segment) AS unsegmented_panels,
       count(*) FILTER (WHERE NOT no_segment) AS issued_segments,
       count(*) FILTER (WHERE NOT no_segment AND hotels = 0) AS empty_segments,
       count(*) FILTER (WHERE commercial) AS commercial_segments,
       count(retained) AS attributable_segments, sum(retained::int) AS retained_picks
FROM ({issued_segments()}) f
GROUP BY data_mode, reason ORDER BY data_mode, reason;
"""


if __name__ == "__main__":
    print(report_sql())
