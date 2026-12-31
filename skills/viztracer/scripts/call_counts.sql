-- Call counts per function, most called first. A huge count with a tiny
-- average is a candidate for per-call overhead: batch it, cache it, or move
-- the work out of the loop. Open calls are counted separately.
-- avg_us is the average over completed calls only.
SELECT name,
       COUNT(*) AS calls,
       SUM(dur < 0) AS open_calls,
       ROUND(AVG(CASE WHEN dur >= 0 THEN dur END) / 1e3, 3) AS avg_us,
       MAX(depth) AS max_depth
FROM slice
WHERE category = 'FEE'
GROUP BY name
ORDER BY calls DESC
LIMIT 30;
