-- Raw crawl store: append-only, no keys or indexes. Re-fetches produce duplicates that normalize.sql collapses
-- (latest seen_at wins). One file per crawl: work/crawl-<version>.duckdb. Rows are inserted by column name; a column
-- a source does not provide is NULL (e.g. v2 players have colour ids, v1 players hex colours).

CREATE TABLE IF NOT EXISTS crawl_meta (key VARCHAR PRIMARY KEY, value VARCHAR);  -- version, started_at, stage

CREATE TABLE IF NOT EXISTS raw_series      (id VARCHAR, name VARCHAR, url VARCHAR, seen_at TIMESTAMP);
CREATE TABLE IF NOT EXISTS raw_game_list   (id VARCHAR, name VARCHAR, url VARCHAR, seen_at TIMESTAMP);
CREATE TABLE IF NOT EXISTS raw_game_series (game_id VARCHAR, series_id VARCHAR, seen_at TIMESTAMP);
CREATE TABLE IF NOT EXISTS raw_games (
    id            VARCHAR,
    name          VARCHAR,
    url           VARCHAR,
    default_timer TINYINT,
    load_times    BOOLEAN,
    emulator      TINYINT,           -- -1: emulators banned, 0: hidden unless asked, 1: shown
    valid_timers  INTEGER,           -- bit 0 time, 1 timeWithLoads, 2 igt
    seen_at       TIMESTAMP
);
CREATE TABLE IF NOT EXISTS raw_categories  (id VARCHAR, game_id VARCHAR, name VARCHAR, time_direction TINYINT,
                                            archived BOOLEAN, seen_at TIMESTAMP);
CREATE TABLE IF NOT EXISTS raw_levels      (id VARCHAR, game_id VARCHAR, name VARCHAR, archived BOOLEAN,
                                            seen_at TIMESTAMP);
-- where a variable applies: category_scope -1 all categories, 1 the one in scope_category_id; level_scope 0 full-game
-- runs, -1 level runs, 1 the level in scope_level_id, -2 both
CREATE TABLE IF NOT EXISTS raw_variables (
    id                VARCHAR,
    game_id           VARCHAR,
    name              VARCHAR,
    is_subcategory    BOOLEAN,
    archived          BOOLEAN,
    position          INTEGER,
    category_scope    INTEGER,
    level_scope       INTEGER,
    scope_category_id VARCHAR,
    scope_level_id    VARCHAR,
    seen_at           TIMESTAMP
);
CREATE TABLE IF NOT EXISTS raw_values      (id VARCHAR, variable_id VARCHAR, game_id VARCHAR, name VARCHAR,
                                            archived BOOLEAN, seen_at TIMESTAMP);
CREATE TABLE IF NOT EXISTS raw_platforms   (id VARCHAR, name VARCHAR, url VARCHAR, seen_at TIMESTAMP);
CREATE TABLE IF NOT EXISTS raw_areas       (id VARCHAR, name VARCHAR, full_name VARCHAR, lb_name VARCHAR,
                                            lb_flag VARCHAR, parent_id VARCHAR, seen_at TIMESTAMP);
CREATE TABLE IF NOT EXISTS raw_colors      (id VARCHAR, name VARCHAR, dark VARCHAR, light VARCHAR, seen_at TIMESTAMP);
CREATE TABLE IF NOT EXISTS raw_players (
    id        VARCHAR,
    name      VARCHAR,
    url       VARCHAR,
    area_id   VARCHAR,
    color1_id VARCHAR,                 -- v2
    color2_id VARCHAR,
    color1    VARCHAR,                 -- v1: hex, dark mode
    color2    VARCHAR,
    is_guest  BOOLEAN,                 -- NULL (v2): derived from the id (v2 guests: 38 chars)
    seen_at   TIMESTAMP
);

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
    date_verified   BIGINT,          -- v1 only
    emulated        BOOLEAN,         -- v1 only
    lb_type         TINYINT          -- 2 = v2 GetGameLeaderboard2, 3 = v1 /runs
);

-- Resume unit. A row is written only after every row of the game has been queued before it (FIFO writer).
CREATE TABLE IF NOT EXISTS crawl_checkpoint (
    game_id     VARCHAR PRIMARY KEY,
    status      VARCHAR,             -- done | error | skipped
    runs        INTEGER,
    error       VARCHAR,
    finished_at TIMESTAMP
);
