-- Raw crawl tables -> intermediate tables (see intermediate_schema.sql), reproducing SpeedStats-V3/scraperuns.py:
-- getGroupName() builds the leaderboard name, Run.getTime() picks the time, guests are 38-character ids.
-- Lookup tables may hold duplicates from re-fetches; the latest seen_at wins.

CREATE OR REPLACE TABLE games_d AS
SELECT id, name, url, default_timer
FROM (SELECT *, ROW_NUMBER() OVER (PARTITION BY id ORDER BY seen_at DESC) AS rn FROM raw_games) WHERE rn = 1;

CREATE OR REPLACE TABLE series_d AS
SELECT id, name, url
FROM (SELECT *, ROW_NUMBER() OVER (PARTITION BY id ORDER BY seen_at DESC) AS rn FROM raw_series) WHERE rn = 1;

CREATE OR REPLACE TABLE game_series_d AS
SELECT DISTINCT game_id, series_id FROM raw_game_series;

CREATE OR REPLACE TABLE platforms_d AS
SELECT id, name, url
FROM (SELECT *, ROW_NUMBER() OVER (PARTITION BY id ORDER BY seen_at DESC) AS rn FROM raw_platforms) WHERE rn = 1;

CREATE OR REPLACE TABLE areas_d AS
SELECT id, name, full_name, lb_name, lb_flag, parent_id
FROM (SELECT *, ROW_NUMBER() OVER (PARTITION BY id ORDER BY seen_at DESC) AS rn FROM raw_areas) WHERE rn = 1;

CREATE OR REPLACE TEMP TABLE colors_d AS
SELECT id, dark
FROM (SELECT *, ROW_NUMBER() OVER (PARTITION BY id ORDER BY seen_at DESC) AS rn FROM raw_colors) WHERE rn = 1;

-- name colours as speedrun.com shows them in dark mode; two colours mean a gradient
CREATE OR REPLACE TABLE players_d AS
SELECT p.id, p.name, p.url, p.area_id,
       nullif(split_part(p.area_id, '/', 1), '') AS country,
       a.lb_flag                                  AS flag,
       coalesce(p.color1, c1.dark)                AS color1,
       coalesce(p.color2, c2.dark)                AS color2,
       coalesce(p.is_guest, length(p.id) = 38)    AS is_guest
FROM (SELECT *, ROW_NUMBER() OVER (PARTITION BY id ORDER BY seen_at DESC) AS rn FROM raw_players) p
LEFT JOIN areas_d a ON a.id = p.area_id
LEFT JOIN colors_d c1 ON c1.id = p.color1_id
LEFT JOIN colors_d c2 ON c2.id = p.color2_id
WHERE rn = 1;

-- categories / levels / subcategory values, latest per id
CREATE OR REPLACE TEMP TABLE categories_d AS
SELECT id, game_id, name, time_direction, coalesce(archived, false) AS archived
FROM (SELECT *, ROW_NUMBER() OVER (PARTITION BY id ORDER BY seen_at DESC) AS rn FROM raw_categories) WHERE rn = 1;

CREATE OR REPLACE TEMP TABLE levels_d AS
SELECT id, name, coalesce(archived, false) AS archived
FROM (SELECT *, ROW_NUMBER() OVER (PARTITION BY id ORDER BY seen_at DESC) AS rn FROM raw_levels) WHERE rn = 1;

-- only values of variables that are subcategories and not archived take part in the leaderboard name
CREATE OR REPLACE TEMP TABLE subcat_values AS
SELECT v.id, v.name, var.position
FROM (SELECT *, ROW_NUMBER() OVER (PARTITION BY id ORDER BY seen_at DESC) AS rn FROM raw_values) v
JOIN (SELECT *, ROW_NUMBER() OVER (PARTITION BY id ORDER BY seen_at DESC) AS rn FROM raw_variables) var
  ON var.id = v.variable_id AND var.rn = 1
WHERE v.rn = 1 AND var.is_subcategory AND NOT var.archived;

-- A board exists for each combination of the live values of the subcategory variables that apply to a category, so
-- v2 shows no run that lacks one of those (no value, or a value since archived). v1 lists such runs anyway.
-- Crawls without scope information (category_scope NULL) are left alone.
CREATE OR REPLACE TEMP TABLE subcat_vars AS
SELECT id, game_id, category_scope, level_scope, scope_category_id, scope_level_id
FROM (SELECT *, ROW_NUMBER() OVER (PARTITION BY id ORDER BY seen_at DESC) AS rn FROM raw_variables)
WHERE rn = 1 AND is_subcategory AND NOT coalesce(archived, false) AND category_scope IS NOT NULL;

CREATE OR REPLACE TEMP TABLE live_values AS
SELECT id, variable_id
FROM (SELECT *, ROW_NUMBER() OVER (PARTITION BY id ORDER BY seen_at DESC) AS rn FROM raw_values)
WHERE rn = 1 AND NOT coalesce(archived, false);

CREATE OR REPLACE TEMP TABLE unboarded_runs AS
SELECT DISTINCT r.run_id
FROM raw_runs r
JOIN subcat_vars sv
  ON sv.game_id = r.game_id
 AND (sv.category_scope = -1 OR sv.scope_category_id = r.category_id)
 AND (sv.level_scope = -2
      OR (sv.level_scope = 0 AND r.level_id IS NULL)
      OR (sv.level_scope = -1 AND r.level_id IS NOT NULL)
      OR (sv.level_scope = 1 AND sv.scope_level_id = r.level_id))
WHERE NOT EXISTS (
    SELECT 1 FROM live_values lv WHERE lv.variable_id = sv.id AND list_contains(coalesce(r.value_ids, []), lv.id)
);

-- runs of games that finished cleanly; a run seen on two pages (board shifted mid-crawl) is kept once.
-- Archived categories and levels have no leaderboard on the site, so their runs do not count.
-- v1 cannot tell a run's time entered as the primary one from the same time entered as "with loads". On a game that
-- times with loads by default, a v1 run with only a real time counts as the with-loads time (as v2 files most of them).
-- v1 also lists runs that v2 leaves off its boards: emulated runs on a game that bans emulators (emulator -1) or hides
-- them unless asked (emulator 0), and runs with no time of a kind the game accepts.
CREATE OR REPLACE TEMP TABLE runs_d AS
SELECT * EXCLUDE (swap, emulator, valid_timers) REPLACE (
    CASE WHEN swap THEN NULL ELSE time END AS time,
    CASE WHEN swap THEN time ELSE time_with_loads END AS time_with_loads
)
FROM (
    SELECT r.*, g.emulator, g.valid_timers,
           r.lb_type = 3 AND g.default_timer = 1 AND coalesce(g.load_times, false)
           AND r.time IS NOT NULL AND r.time_with_loads IS NULL AND r.igt IS NULL AS swap
    FROM raw_runs r
    LEFT JOIN (SELECT id, default_timer, load_times, emulator, valid_timers
               FROM (SELECT *, ROW_NUMBER() OVER (PARTITION BY id ORDER BY seen_at DESC) AS rn FROM raw_games)
               WHERE rn = 1) g ON g.id = r.game_id
)
WHERE NOT (lb_type = 3 AND coalesce(emulated, false) AND emulator IN (-1, 0))
  AND NOT (lb_type = 3 AND valid_timers IS NOT NULL AND NOT (
        (CASE WHEN swap THEN false ELSE time IS NOT NULL END AND valid_timers & 1 > 0)
        OR ((CASE WHEN swap THEN time ELSE time_with_loads END) IS NOT NULL AND valid_timers & 2 > 0)
        OR (igt IS NOT NULL AND valid_timers & 4 > 0)))
  AND game_id IN (SELECT game_id FROM crawl_checkpoint WHERE status = 'done')
  AND category_id NOT IN (SELECT id FROM categories_d WHERE archived)
  AND (level_id IS NULL OR level_id NOT IN (SELECT id FROM levels_d WHERE archived))
  AND run_id NOT IN (SELECT run_id FROM unboarded_runs)
QUALIFY ROW_NUMBER() OVER (PARTITION BY run_id ORDER BY ord) = 1;

-- The words of a board name follow the order the API listed a run's values in. Runs from v1 (lb_type 3) are
-- ordered by variable position instead, which is how v1 lists them; v2's own order has no rule we can reproduce.
CREATE OR REPLACE TEMP TABLE run_subcats AS
SELECT run_id, string_agg(sv.name, ', ' ORDER BY CASE WHEN u.lb_type = 3 THEN sv.position END, u.pos) AS subcat_text
FROM (
    SELECT run_id, lb_type, unnest(value_ids) AS value_id, generate_subscripts(value_ids, 1) AS pos FROM runs_d
) u
JOIN subcat_values sv ON sv.id = u.value_id
GROUP BY run_id;

-- `ord` only breaks ties (equal date and submission time) and v2 lists a board by time, then date, then submission
-- time; v1 runs get the same order here, as v1 has no board order of its own.
CREATE OR REPLACE TABLE scored_input AS
WITH si AS (
SELECT
    r.lb_type, r.ord, r.run_id, r.game_id, r.platform_id, r.player_ids,
    g.name || ': ' || c.name
      || CASE WHEN r.level_id IS NOT NULL THEN ', ' || l.name ELSE '' END
      || CASE WHEN rs.subcat_text IS NOT NULL THEN ' - ' || rs.subcat_text ELSE '' END AS leaderboard_name,
    c.time_direction = 1 AS is_reverse,
    -- The board's primary timer (defaultTimer: 0 = time, 1 = timeWithLoads, 2 = igt), falling back to the others;
    -- IGT-only runs on an RTA-timed board carry +1e7 so they sort last
    CASE g.default_timer
         WHEN 1 THEN coalesce(r.time_with_loads, r.time, r.igt + 10000000.0)
         WHEN 2 THEN coalesce(r.igt, r.time, r.time_with_loads)
         ELSE coalesce(r.time, r.time_with_loads, r.igt + 10000000.0) END AS t,
    (CASE g.default_timer WHEN 1 THEN r.time_with_loads WHEN 2 THEN r.igt ELSE r.time END) IS NULL AS missing_primary,
    coalesce(r.date, 0)                    AS date,
    coalesce(r.date_submitted, 2147483647) AS date_submitted,
    r.level_id IS NOT NULL                 AS is_level_run
FROM runs_d r
JOIN games_d g      ON g.id = r.game_id
JOIN categories_d c ON c.id = r.category_id
LEFT JOIN levels_d l    ON l.id = r.level_id
LEFT JOIN run_subcats rs ON rs.run_id = r.run_id
)
SELECT
    CASE WHEN lb_type = 3
         THEN ROW_NUMBER() OVER (PARTITION BY lb_type = 3
                                 ORDER BY leaderboard_name,
                                          CASE WHEN is_reverse THEN -t ELSE t END
                                            + CASE WHEN missing_primary THEN 10000000.0 ELSE 0 END,
                                          date, date_submitted, run_id)
         ELSE ord END AS ord,
    run_id, game_id, platform_id, player_ids, leaderboard_name, is_reverse, t, missing_primary, date, date_submitted,
    is_level_run
FROM si
ORDER BY ord;
