"""Idempotent DDL. Every table upserts on a natural primary key — that PK is the
deduplication: re-collecting an overlapping window (GitHub returns a trailing 14
days every day; GSC lags ~2 days) rewrites the same rows instead of duplicating."""

DDL = [
    """CREATE TABLE IF NOT EXISTS repo_traffic_daily (
        repo           text        NOT NULL,
        day            date        NOT NULL,
        views          integer     NOT NULL DEFAULT 0,
        views_uniques  integer     NOT NULL DEFAULT 0,
        clones         integer     NOT NULL DEFAULT 0,
        clones_uniques integer     NOT NULL DEFAULT 0,
        updated_at     timestamptz NOT NULL DEFAULT now(),
        PRIMARY KEY (repo, day)
    )""",
    """CREATE TABLE IF NOT EXISTS repo_referrers_daily (
        snapshot_day date    NOT NULL,
        repo         text    NOT NULL,
        referrer     text    NOT NULL,
        count        integer NOT NULL,
        uniques      integer NOT NULL,
        PRIMARY KEY (snapshot_day, repo, referrer)
    )""",
    """CREATE TABLE IF NOT EXISTS repo_paths_daily (
        snapshot_day date    NOT NULL,
        repo         text    NOT NULL,
        path         text    NOT NULL,
        title        text,
        count        integer NOT NULL,
        uniques      integer NOT NULL,
        PRIMARY KEY (snapshot_day, repo, path)
    )""",
    """CREATE TABLE IF NOT EXISTS gsc_daily (
        site        text             NOT NULL,
        day         date             NOT NULL,
        page        text             NOT NULL,
        query       text             NOT NULL,
        clicks      integer          NOT NULL,
        impressions integer          NOT NULL,
        position    double precision NOT NULL,
        PRIMARY KEY (site, day, page, query)
    )""",
    # Date-only Search Analytics includes anonymized queries that disappear
    # when query/page dimensions are requested.
    """CREATE TABLE IF NOT EXISTS gsc_date_daily (
        site        text    NOT NULL,
        day         date    NOT NULL,
        clicks      integer NOT NULL,
        impressions integer NOT NULL,
        PRIMARY KEY (site, day)
    )""",
    # host is part of the PK because the Cloudflare token is account-scoped and
    # the account serves several unrelated sites. Without it, every site's "/"
    # collapses into one row.
    """CREATE TABLE IF NOT EXISTS cf_rum_daily (
        day          date    NOT NULL,
        host         text    NOT NULL DEFAULT '',
        path         text    NOT NULL,
        referer_host text    NOT NULL DEFAULT '',
        pageviews    integer NOT NULL,
        PRIMARY KEY (day, host, path, referer_host)
    )""",
    # Visits must be queried at host/day grain: summing path-level visits
    # would count a single visit again for each page it touched.
    """CREATE TABLE IF NOT EXISTS cf_rum_site_daily (
        day       date    NOT NULL,
        host      text    NOT NULL,
        visits    bigint  NOT NULL,
        pageviews bigint  NOT NULL,
        PRIMARY KEY (day, host)
    )""",
    # Zone-scoped edge requests, client-facing only (requestSource eyeball),
    # by crawler class. Cloudflare keeps this dataset ~32 days; the table is
    # the durable history. See sources/cf_edge.py for why the filter matters.
    """CREATE TABLE IF NOT EXISTS cf_edge_daily (
        day          date    NOT NULL,
        host         text    NOT NULL,
        agent_class  text    NOT NULL,
        status_class text    NOT NULL,
        requests     integer NOT NULL,
        PRIMARY KEY (day, host, agent_class, status_class)
    )""",
    # Googlebot fetches by path class: "page fetches excluding robots.txt and
    # sitemaps" is the leading indicator for a new site's indexation.
    """CREATE TABLE IF NOT EXISTS cf_googlebot_paths_daily (
        day            date    NOT NULL,
        host           text    NOT NULL,
        path_class     text    NOT NULL,
        status_class   text    NOT NULL,
        requests       integer NOT NULL,
        distinct_paths integer NOT NULL DEFAULT 0,
        PRIMARY KEY (day, host, path_class, status_class)
    )""",
    """CREATE TABLE IF NOT EXISTS cf_pages_functions_daily (
        day         date    NOT NULL,
        project     text    NOT NULL,
        status      text    NOT NULL DEFAULT '',
        requests    integer NOT NULL,
        errors      integer NOT NULL DEFAULT 0,
        subrequests integer NOT NULL DEFAULT 0,
        PRIMARY KEY (day, project, status)
    )""",
    # Weekly URL Inspection sample; one row per inspected URL per sample day.
    # page_class is the configured sitemap prefix the URL was drawn for.
    """CREATE TABLE IF NOT EXISTS gsc_index_sample (
        sample_day       date        NOT NULL,
        site             text        NOT NULL,
        page_class       text        NOT NULL,
        url              text        NOT NULL,
        verdict          text        NOT NULL DEFAULT '',
        coverage_state   text        NOT NULL DEFAULT '',
        indexing_state   text        NOT NULL DEFAULT '',
        page_fetch_state text        NOT NULL DEFAULT '',
        robots_state     text        NOT NULL DEFAULT '',
        last_crawl       timestamptz,
        google_canonical text        NOT NULL DEFAULT '',
        PRIMARY KEY (sample_day, site, url)
    )""",
    # GA4, keyed by the property's label (the site host), not its numeric id.
    # users columns are per-row distinct counts and do not sum across rows.
    """CREATE TABLE IF NOT EXISTS ga4_daily (
        property         text             NOT NULL,
        day              date             NOT NULL,
        channel          text             NOT NULL,
        source           text             NOT NULL,
        country          text             NOT NULL,
        sessions         integer          NOT NULL,
        engaged_sessions integer          NOT NULL,
        total_users      integer          NOT NULL,
        new_users        integer          NOT NULL,
        page_views       integer          NOT NULL,
        engagement_sec   double precision NOT NULL,
        PRIMARY KEY (property, day, channel, source, country)
    )""",
    """CREATE TABLE IF NOT EXISTS ga4_pages_daily (
        property       text             NOT NULL,
        day            date             NOT NULL,
        host           text             NOT NULL,
        path           text             NOT NULL,
        page_views     integer          NOT NULL,
        active_users   integer          NOT NULL,
        engagement_sec double precision NOT NULL,
        PRIMARY KEY (property, day, host, path)
    )""",
    # Keep every v1 position, including the indexed site and the blob site.
    # Classification is retained in raw data and only filtered by readers.
    """CREATE TABLE IF NOT EXISTS fp_events (
        event_id       text             PRIMARY KEY,
        timestamp      timestamptz      NOT NULL,
        index_site     text             NOT NULL,
        site           text             NOT NULL,
        path           text             NOT NULL,
        event          text             NOT NULL,
        link_id        text             NOT NULL,
        subid          text             NOT NULL,
        ref_host       text             NOT NULL,
        utm_source     text             NOT NULL,
        utm_medium     text             NOT NULL,
        utm_campaign   text             NOT NULL,
        country        text             NOT NULL,
        bot_class      text             NOT NULL,
        pv_id          text             NOT NULL,
        schema_version text             NOT NULL,
        value          double precision NOT NULL,
        weight         bigint           NOT NULL CHECK (weight >= 1)
    )""",
    """CREATE TABLE IF NOT EXISTS fp_events_daily (
        day       date   NOT NULL,
        site      text   NOT NULL,
        path      text   NOT NULL,
        event     text   NOT NULL,
        subid     text   NOT NULL,
        bot_class text   NOT NULL,
        count     bigint NOT NULL,
        PRIMARY KEY (day, site, path, event, subid, bot_class)
    )""",
    # Mirror of the private jedarden/tiktok-engine git repo (its DN-16). The
    # engine stays the source of truth; this is a daily read-only copy. A
    # snapshot row is one observed checkpoint of one post from one capture
    # path, so (post_id, checkpoint, source) is the natural key and the latest
    # capturedAt within a source wins -- re-capturing 7d a week later is a
    # fuller observation of the same checkpoint, not a second checkpoint.
    """CREATE TABLE IF NOT EXISTS tiktok_accounts (
        alias      text        NOT NULL,
        niche      text        NOT NULL DEFAULT '',
        handle     text        NOT NULL DEFAULT '',
        status     text        NOT NULL DEFAULT '',
        created_at date,
        PRIMARY KEY (alias)
    )""",
    """CREATE TABLE IF NOT EXISTS tiktok_posts (
        post_id     text        NOT NULL,
        deck_id     text        NOT NULL DEFAULT '',
        account     text        NOT NULL,
        posted_at   timestamptz NOT NULL,
        url         text        NOT NULL DEFAULT '',
        mode        text        NOT NULL DEFAULT '',
        ai_label_on boolean     NOT NULL DEFAULT false,
        status      text        NOT NULL DEFAULT '',
        PRIMARY KEY (post_id)
    )""",
    """CREATE TABLE IF NOT EXISTS tiktok_snapshots (
        post_id           text             NOT NULL,
        checkpoint        text             NOT NULL,
        source            text             NOT NULL,
        captured_at       timestamptz      NOT NULL,
        views             bigint           NOT NULL DEFAULT 0,
        likes             bigint           NOT NULL DEFAULT 0,
        comments          bigint           NOT NULL DEFAULT 0,
        shares            bigint           NOT NULL DEFAULT 0,
        saves             bigint           NOT NULL DEFAULT 0,
        followers_gained  bigint           NOT NULL DEFAULT 0,
        avg_watch_seconds double precision,
        full_watch_rate   double precision,
        PRIMARY KEY (post_id, checkpoint, source)
    )""",
    """CREATE TABLE IF NOT EXISTS tiktok_experiments (
        exp_id             text             NOT NULL,
        account            text             NOT NULL DEFAULT '',
        variable           text             NOT NULL DEFAULT '',
        arm_a              text             NOT NULL DEFAULT '',
        arm_b              text             NOT NULL DEFAULT '',
        status             text             NOT NULL DEFAULT '',
        start_date         date,
        outcome            text             NOT NULL DEFAULT '',
        call               text             NOT NULL DEFAULT '',
        decided_at         timestamptz,
        n_a                integer          NOT NULL DEFAULT 0,
        n_b                integer          NOT NULL DEFAULT 0,
        diff_median_log10  double precision,
        PRIMARY KEY (exp_id)
    )""",
    """CREATE TABLE IF NOT EXISTS collect_runs (
        id            bigserial   PRIMARY KEY,
        started_at    timestamptz NOT NULL DEFAULT now(),
        finished_at   timestamptz,
        source        text        NOT NULL,
        status        text        NOT NULL,
        rows_upserted integer     NOT NULL DEFAULT 0,
        message       text
    )""",
]

UPSERTS = {
    # tiktok_* are mirrors, not observations: the engine's git history is the
    # durable record, so the mirror simply becomes the file contents.
    "tiktok_accounts": """
        INSERT INTO tiktok_accounts (alias, niche, handle, status, created_at)
        VALUES (%s, %s, %s, %s, %s)
        ON CONFLICT (alias) DO UPDATE SET
            niche = EXCLUDED.niche, handle = EXCLUDED.handle,
            status = EXCLUDED.status, created_at = EXCLUDED.created_at""",
    "tiktok_posts": """
        INSERT INTO tiktok_posts
            (post_id, deck_id, account, posted_at, url, mode, ai_label_on, status)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT (post_id) DO UPDATE SET
            deck_id = EXCLUDED.deck_id, account = EXCLUDED.account,
            posted_at = EXCLUDED.posted_at, url = EXCLUDED.url,
            mode = EXCLUDED.mode, ai_label_on = EXCLUDED.ai_label_on,
            status = EXCLUDED.status""",
    # A checkpoint re-captured later by the same source supersedes it, so the
    # write is guarded on captured_at: a stale line (old export replayed) never
    # rolls an already-stored observation backwards.
    "tiktok_snapshots": """
        INSERT INTO tiktok_snapshots
            (post_id, checkpoint, source, captured_at, views, likes, comments,
             shares, saves, followers_gained, avg_watch_seconds, full_watch_rate)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT (post_id, checkpoint, source) DO UPDATE SET
            captured_at       = EXCLUDED.captured_at,
            views             = EXCLUDED.views, likes = EXCLUDED.likes,
            comments          = EXCLUDED.comments, shares = EXCLUDED.shares,
            saves             = EXCLUDED.saves,
            followers_gained  = EXCLUDED.followers_gained,
            avg_watch_seconds = EXCLUDED.avg_watch_seconds,
            full_watch_rate   = EXCLUDED.full_watch_rate
        WHERE EXCLUDED.captured_at >= tiktok_snapshots.captured_at""",
    "tiktok_experiments": """
        INSERT INTO tiktok_experiments
            (exp_id, account, variable, arm_a, arm_b, status, start_date,
             outcome, call, decided_at, n_a, n_b, diff_median_log10)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT (exp_id) DO UPDATE SET
            account = EXCLUDED.account, variable = EXCLUDED.variable,
            arm_a = EXCLUDED.arm_a, arm_b = EXCLUDED.arm_b,
            status = EXCLUDED.status, start_date = EXCLUDED.start_date,
            outcome = EXCLUDED.outcome, call = EXCLUDED.call,
            decided_at = EXCLUDED.decided_at, n_a = EXCLUDED.n_a,
            n_b = EXCLUDED.n_b, diff_median_log10 = EXCLUDED.diff_median_log10""",
    "fp_events": """
        INSERT INTO fp_events
            (event_id, timestamp, index_site, site, path, event, link_id, subid,
             ref_host, utm_source, utm_medium, utm_campaign, country, bot_class,
             pv_id, schema_version, value, weight)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT (event_id) DO NOTHING
        RETURNING event_id""",
    "fp_events_daily": """
        INSERT INTO fp_events_daily (day, site, path, event, subid, bot_class, count)
        VALUES (%s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT (day, site, path, event, subid, bot_class) DO UPDATE SET
            count = fp_events_daily.count + EXCLUDED.count""",
    # Counts for the current (partial) day grow between collections; GREATEST keeps
    # the fullest observation. Fully elapsed days are stable, so this is exact.
    "repo_traffic_daily": """
        INSERT INTO repo_traffic_daily AS t
            (repo, day, views, views_uniques, clones, clones_uniques, updated_at)
        VALUES (%s, %s, %s, %s, %s, %s, now())
        ON CONFLICT (repo, day) DO UPDATE SET
            views          = GREATEST(t.views,          EXCLUDED.views),
            views_uniques  = GREATEST(t.views_uniques,  EXCLUDED.views_uniques),
            clones         = GREATEST(t.clones,         EXCLUDED.clones),
            clones_uniques = GREATEST(t.clones_uniques, EXCLUDED.clones_uniques),
            updated_at     = now()""",
    "repo_referrers_daily": """
        INSERT INTO repo_referrers_daily (snapshot_day, repo, referrer, count, uniques)
        VALUES (%s, %s, %s, %s, %s)
        ON CONFLICT (snapshot_day, repo, referrer) DO UPDATE SET
            count = EXCLUDED.count, uniques = EXCLUDED.uniques""",
    "repo_paths_daily": """
        INSERT INTO repo_paths_daily (snapshot_day, repo, path, title, count, uniques)
        VALUES (%s, %s, %s, %s, %s, %s)
        ON CONFLICT (snapshot_day, repo, path) DO UPDATE SET
            title = EXCLUDED.title, count = EXCLUDED.count, uniques = EXCLUDED.uniques""",
    "gsc_daily": """
        INSERT INTO gsc_daily (site, day, page, query, clicks, impressions, position)
        VALUES (%s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT (site, day, page, query) DO UPDATE SET
            clicks = EXCLUDED.clicks, impressions = EXCLUDED.impressions,
            position = EXCLUDED.position""",
    "gsc_date_daily": """
        INSERT INTO gsc_date_daily (site, day, clicks, impressions)
        VALUES (%s, %s, %s, %s)
        ON CONFLICT (site, day) DO UPDATE SET
            clicks = EXCLUDED.clicks, impressions = EXCLUDED.impressions""",
    "cf_rum_daily": """
        INSERT INTO cf_rum_daily (day, host, path, referer_host, pageviews)
        VALUES (%s, %s, %s, %s, %s)
        ON CONFLICT (day, host, path, referer_host) DO UPDATE SET
            pageviews = GREATEST(cf_rum_daily.pageviews, EXCLUDED.pageviews)""",
    "cf_rum_site_daily": """
        INSERT INTO cf_rum_site_daily (day, host, visits, pageviews)
        VALUES (%s, %s, %s, %s)
        ON CONFLICT (day, host) DO UPDATE SET
            visits = GREATEST(cf_rum_site_daily.visits, EXCLUDED.visits),
            pageviews = GREATEST(cf_rum_site_daily.pageviews, EXCLUDED.pageviews)""",
    "cf_edge_daily": """
        INSERT INTO cf_edge_daily (day, host, agent_class, status_class, requests)
        VALUES (%s, %s, %s, %s, %s)
        ON CONFLICT (day, host, agent_class, status_class) DO UPDATE SET
            requests = GREATEST(cf_edge_daily.requests, EXCLUDED.requests)""",
    "cf_googlebot_paths_daily": """
        INSERT INTO cf_googlebot_paths_daily
            (day, host, path_class, status_class, requests, distinct_paths)
        VALUES (%s, %s, %s, %s, %s, %s)
        ON CONFLICT (day, host, path_class, status_class) DO UPDATE SET
            requests       = GREATEST(cf_googlebot_paths_daily.requests, EXCLUDED.requests),
            distinct_paths = GREATEST(cf_googlebot_paths_daily.distinct_paths, EXCLUDED.distinct_paths)""",
    "cf_pages_functions_daily": """
        INSERT INTO cf_pages_functions_daily (day, project, status, requests, errors, subrequests)
        VALUES (%s, %s, %s, %s, %s, %s)
        ON CONFLICT (day, project, status) DO UPDATE SET
            requests    = GREATEST(cf_pages_functions_daily.requests,    EXCLUDED.requests),
            errors      = GREATEST(cf_pages_functions_daily.errors,      EXCLUDED.errors),
            subrequests = GREATEST(cf_pages_functions_daily.subrequests, EXCLUDED.subrequests)""",
    # A re-inspection on the same sample day is a newer observation; overwrite.
    "gsc_index_sample": """
        INSERT INTO gsc_index_sample
            (sample_day, site, page_class, url, verdict, coverage_state, indexing_state,
             page_fetch_state, robots_state, last_crawl, google_canonical)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT (sample_day, site, url) DO UPDATE SET
            page_class = EXCLUDED.page_class, verdict = EXCLUDED.verdict,
            coverage_state = EXCLUDED.coverage_state, indexing_state = EXCLUDED.indexing_state,
            page_fetch_state = EXCLUDED.page_fetch_state, robots_state = EXCLUDED.robots_state,
            last_crawl = EXCLUDED.last_crawl, google_canonical = EXCLUDED.google_canonical""",
    # Overwrite, not GREATEST: GA reprocesses recent days and its numbers can
    # move down as well as up (late bot filtering, thresholding).
    "ga4_daily": """
        INSERT INTO ga4_daily
            (property, day, channel, source, country, sessions, engaged_sessions,
             total_users, new_users, page_views, engagement_sec)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT (property, day, channel, source, country) DO UPDATE SET
            sessions = EXCLUDED.sessions, engaged_sessions = EXCLUDED.engaged_sessions,
            total_users = EXCLUDED.total_users, new_users = EXCLUDED.new_users,
            page_views = EXCLUDED.page_views, engagement_sec = EXCLUDED.engagement_sec""",
    "ga4_pages_daily": """
        INSERT INTO ga4_pages_daily
            (property, day, host, path, page_views, active_users, engagement_sec)
        VALUES (%s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT (property, day, host, path) DO UPDATE SET
            page_views = EXCLUDED.page_views, active_users = EXCLUDED.active_users,
            engagement_sec = EXCLUDED.engagement_sec""",
}

# Idempotent, run after DDL. CREATE TABLE IF NOT EXISTS cannot reshape a table
# that already exists, so GSC's site dimension and RUM's host dimension need
# explicit migrations. Their defaults preserve uniqueness under the wider keys,
# so the primary-key swaps cannot fail on existing rows.
MIGRATIONS = [
    # Rows collected before multi-property support all came from jedarden.com.
    # Giving them that property before widening the PK preserves every row and
    # prevents a DevImprint page/query tuple from overwriting it.
    "ALTER TABLE gsc_daily ADD COLUMN IF NOT EXISTS site text NOT NULL DEFAULT 'sc-domain:jedarden.com'",
    """DO $$
       BEGIN
         IF NOT EXISTS (
           SELECT 1
           FROM pg_index i
           JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = ANY(i.indkey)
           WHERE i.indrelid = 'gsc_daily'::regclass
             AND i.indisprimary
             AND a.attname = 'site'
         ) THEN
           ALTER TABLE gsc_daily DROP CONSTRAINT IF EXISTS gsc_daily_pkey;
           ALTER TABLE gsc_daily ADD PRIMARY KEY (site, day, page, query);
         END IF;
       END $$""",
    "ALTER TABLE cf_rum_daily ADD COLUMN IF NOT EXISTS host text NOT NULL DEFAULT ''",
    """DO $$
       BEGIN
         IF NOT EXISTS (
           SELECT 1
           FROM pg_index i
           JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = ANY(i.indkey)
           WHERE i.indrelid = 'cf_rum_daily'::regclass
             AND i.indisprimary
             AND a.attname = 'host'
         ) THEN
           ALTER TABLE cf_rum_daily DROP CONSTRAINT IF EXISTS cf_rum_daily_pkey;
           ALTER TABLE cf_rum_daily ADD PRIMARY KEY (day, host, path, referer_host);
         END IF;
       END $$""",
]
