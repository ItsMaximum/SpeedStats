-- Raw crawl store: append-only, no keys or indexes. Re-fetches produce duplicates that normalize.sql collapses
-- (latest seen_at wins). One file per crawl: work/crawl-<version>.duckdb.

CREATE TABLE IF NOT EXISTS crawl_meta (key VARCHAR PRIMARY KEY, value VARCHAR);  -- version, started_at, stage

CREATE TABLE IF NOT EXISTS raw_series      (id VARCHAR, name VARCHAR, url VARCHAR, seen_at TIMESTAMP);
CREATE TABLE IF NOT EXISTS raw_game_list   (id VARCHAR, name VARCHAR, url VARCHAR, seen_at TIMESTAMP);
CREATE TABLE IF NOT EXISTS raw_game_series (game_id VARCHAR, series_id VARCHAR, seen_at TIMESTAMP);
CREATE TABLE IF NOT EXISTS raw_games       (id VARCHAR, name VARCHAR, url VARCHAR, default_timer TINYINT, seen_at TIMESTAMP);
CREATE TABLE IF NOT EXISTS raw_categories  (id VARCHAR, game_id VARCHAR, name VARCHAR, time_direction TINYINT,
                                            archived BOOLEAN, seen_at TIMESTAMP);
CREATE TABLE IF NOT EXISTS raw_levels      (id VARCHAR, game_id VARCHAR, name VARCHAR, seen_at TIMESTAMP);
CREATE TABLE IF NOT EXISTS raw_variables   (id VARCHAR, game_id VARCHAR, name VARCHAR, is_subcategory BOOLEAN,
                                            archived BOOLEAN, seen_at TIMESTAMP);
CREATE TABLE IF NOT EXISTS raw_values      (id VARCHAR, variable_id VARCHAR, game_id VARCHAR, name VARCHAR,
                                            seen_at TIMESTAMP);
CREATE TABLE IF NOT EXISTS raw_platforms   (id VARCHAR, name VARCHAR, url VARCHAR, seen_at TIMESTAMP);
CREATE TABLE IF NOT EXISTS raw_areas       (id VARCHAR, name VARCHAR, full_name VARCHAR, lb_name VARCHAR,
                                            lb_flag VARCHAR, parent_id VARCHAR, seen_at TIMESTAMP);
CREATE TABLE IF NOT EXISTS raw_colors      (id VARCHAR, name VARCHAR, dark VARCHAR, light VARCHAR, seen_at TIMESTAMP);
CREATE TABLE IF NOT EXISTS raw_players     (id VARCHAR, name VARCHAR, url VARCHAR, area_id VARCHAR, color1_id VARCHAR,
                                            color2_id VARCHAR, seen_at TIMESTAMP);

CREATE TABLE IF NOT EXISTS raw_runs (
    ord             BIGINT,          -- insertion order
    run_id          VARCHAR,
    game_id         VARCHAR,
    category_id     VARCHAR,
    level_id        VARCHAR,         -- NULL for full-game runs
    value_ids       VARCHAR[],       -- as returned, in order
    player_ids      VARCHAR[],       -- as returned, in order
    platform_id     VARCHAR,
    time            DOUBLE,          -- seconds; NULL when absent
    time_with_loads DOUBLE,
    igt             DOUBLE,
    date            BIGINT,          -- unix seconds; 0 or NULL when unknown
    date_submitted  BIGINT,
    lb_type         TINYINT,         -- 1 = GetGameLeaderboard, 2 = GetGameLeaderboard2, 3 = v1 /runs
    page            INTEGER
);

-- Columns added with the v1 runs fetcher; ADD COLUMN keeps older crawl files usable (NULL = not recorded)
ALTER TABLE raw_runs      ADD COLUMN IF NOT EXISTS date_verified BIGINT;   -- unix seconds
ALTER TABLE raw_levels    ADD COLUMN IF NOT EXISTS archived BOOLEAN;
ALTER TABLE raw_variables ADD COLUMN IF NOT EXISTS position INTEGER;
ALTER TABLE raw_values    ADD COLUMN IF NOT EXISTS archived BOOLEAN;
ALTER TABLE raw_games     ADD COLUMN IF NOT EXISTS load_times BOOLEAN;
ALTER TABLE raw_games     ADD COLUMN IF NOT EXISTS emulator TINYINT;       -- -1: emulators banned
ALTER TABLE raw_games     ADD COLUMN IF NOT EXISTS valid_timers INTEGER;   -- bit 0 time, 1 timeWithLoads, 2 igt
ALTER TABLE raw_runs      ADD COLUMN IF NOT EXISTS emulated BOOLEAN;
-- where a variable applies: category_scope -1 all categories, 1 the one in scope_category_id; level_scope 0 full-game
-- runs, -1 level runs, 1 the level in scope_level_id, -2 both
ALTER TABLE raw_variables ADD COLUMN IF NOT EXISTS category_scope INTEGER;
ALTER TABLE raw_variables ADD COLUMN IF NOT EXISTS level_scope INTEGER;
ALTER TABLE raw_variables ADD COLUMN IF NOT EXISTS scope_category_id VARCHAR;
ALTER TABLE raw_variables ADD COLUMN IF NOT EXISTS scope_level_id VARCHAR;
ALTER TABLE raw_players   ADD COLUMN IF NOT EXISTS is_guest BOOLEAN;       -- NULL: derive from the id (v2 guests: 38 chars)
ALTER TABLE raw_players   ADD COLUMN IF NOT EXISTS color1 VARCHAR;         -- hex, dark mode; NULL: look up color1_id
ALTER TABLE raw_players   ADD COLUMN IF NOT EXISTS color2 VARCHAR;

-- Resume unit. A row is written only after every row of the game has been queued before it (FIFO writer).
CREATE TABLE IF NOT EXISTS crawl_checkpoint (
    game_id     VARCHAR PRIMARY KEY,
    status      VARCHAR,             -- done | error | skipped
    categories  INTEGER,
    pages       INTEGER,
    runs        INTEGER,
    error       VARCHAR,
    finished_at TIMESTAMP
);
