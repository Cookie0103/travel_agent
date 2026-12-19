-- 当前最终选用的推荐酒店，每个会话的每个住宿段最多一行。
-- 位置按页面的不同酒店计数；金额是当次整段榜单的模拟期望值。
-- 共享选用归因口径。hotel_funnel.py 复用此 CTE，保留非商业展示。
WITH picked AS (
SELECT req.session_id, pick.day::date AS check_in, (pick.value->>'check_out')::date AS check_out,
       decision.id AS selection_origin_run_id, display.run_id AS display_run_id,
       display.sequence AS display_sequence, ranked.hotel_id, ranked.position,
       offer.id AS selected_evidence_id, pick.value->'ranking_origin'->>'method' AS selection_method,
       receipt->>'source' AS score_source, receipt->>'parameter_version' AS parameter_version,
       (policy->>'baseline_jpy')::numeric AS baseline_jpy,
       (policy->>'selected_jpy')::numeric AS selected_jpy, policy->>'reason' AS reason
FROM travel_requests req
CROSS JOIN LATERAL jsonb_each(req.request_details->'hotel_flow'->'picks') pick(day, value)
JOIN task_runs decision ON decision.id = (pick.value->'ranking_origin'->>'run_id')::uuid
    AND decision.session_id = req.session_id
JOIN evidence offer ON offer.id = (pick.value->>'evidence_id')::uuid
    AND offer.session_id = req.session_id AND offer.user_id = decision.user_id
    AND offer.kind = 'hotel_offer' AND NOT offer.invalidated
-- 先确定用户选酒店时页面上最近的比较卡，再检查是否符合计分条件。
-- 后一次展示不合格时，不能回头认领更早的一张榜单。
CROSS JOIN LATERAL (
    SELECT shown.id AS run_id, panel.*
    FROM task_runs shown
    CROSS JOIN LATERAL (
        SELECT e.sequence, e.commerce_score AS receipt, e.payload->'presentation'->'data' AS data
        FROM run_events e
        WHERE e.run_id = shown.id AND e.payload->>'kind' = 'presentation'
          AND e.payload->'presentation'->'data'->>'component' = 'hotel_comparison'
        ORDER BY e.sequence DESC LIMIT 1
    ) panel
    WHERE shown.session_id = req.session_id AND shown.user_id = decision.user_id
      AND shown.created_at < decision.created_at
      AND (jsonb_array_length(data->'cards') > 0 OR jsonb_array_length(data->'segments') > 0)
    ORDER BY shown.created_at DESC, shown.id DESC
    LIMIT 1
) display
CROSS JOIN LATERAL jsonb_array_elements(data->'segments') WITH ORDINALITY AS stay(segment, n)
CROSS JOIN LATERAL jsonb_array_elements(receipt->'selection'->'groups') AS groups(policy)
CROSS JOIN LATERAL (
    SELECT card->>'hotel_id' AS hotel_id, row_number() OVER (ORDER BY min(ord)) AS position,
           bool_or(card->>'evidence_id' = pick.value->>'evidence_id') AS exact_offer,
           bool_or(card->>'data_mode' = offer.payload->>'data_mode') AS same_provider_mode
    FROM jsonb_array_elements(data->'cards') WITH ORDINALITY AS cards(card, ord)
    WHERE (segment->'evidence_ids') ? (card->>'evidence_id')
    GROUP BY card->>'hotel_id'
) ranked
WHERE receipt->>'request_revision' = pick.value->'ranking_origin'->>'revision'
  AND (pick.value->'ranking_origin'->>'display_run_id' IS NULL
       OR display.run_id = (pick.value->'ranking_origin'->>'display_run_id')::uuid)
  AND segment->>'check_in' = pick.day AND segment->>'check_out' = pick.value->>'check_out'
  AND (policy->>'segment')::int = stay.n - 1
  AND ranked.hotel_id = offer.payload->'value'->>'hotel_id'
  AND (ranked.exact_offer OR (pick.value->'ranking_origin'->>'method' = 'name' AND ranked.same_provider_mode))
)
-- ranked-only
SELECT session_id, check_in, check_out, selection_origin_run_id, display_run_id,
       display_sequence, hotel_id, position, selected_evidence_id, selection_method,
       score_source, parameter_version, baseline_jpy, selected_jpy
FROM picked
WHERE reason IN ('commercial_optimum', 'commercial_ranking')
  AND selected_jpy IS NOT NULL AND baseline_jpy IS NOT NULL;
