"""Versioned platform database migrations.

The original Shadow Files schema (``database/schema.py``) keeps its own
``schema_version`` contract. The platform layer adds its tables through
this independent, append-only migration chain so existing databases and
existing tests remain untouched.

Rules:
- migrations are additive and idempotent;
- once a version is recorded it is never edited;
- new versions are appended to ``MIGRATIONS``.
"""

from __future__ import annotations

MIGRATIONS: list[tuple[int, str]] = [
    (
        1,
        """
        CREATE TABLE IF NOT EXISTS channels (
            channel_id TEXT PRIMARY KEY,
            slug TEXT NOT NULL UNIQUE,
            name TEXT NOT NULL,
            niche TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'ACTIVE',
            description TEXT NOT NULL DEFAULT '',
            audience TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            archived_at TEXT
        );

        CREATE INDEX IF NOT EXISTS idx_channels_status
            ON channels(status);

        CREATE TABLE IF NOT EXISTS channel_settings (
            channel_id TEXT NOT NULL,
            key TEXT NOT NULL,
            value TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            PRIMARY KEY (channel_id, key),
            FOREIGN KEY (channel_id) REFERENCES channels(channel_id)
                ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS channel_branding (
            channel_id TEXT PRIMARY KEY,
            primary_color TEXT NOT NULL,
            secondary_color TEXT NOT NULL,
            font_family TEXT NOT NULL,
            tone TEXT NOT NULL,
            logo_path TEXT,
            guidelines TEXT NOT NULL DEFAULT '{}',
            updated_at TEXT NOT NULL,
            FOREIGN KEY (channel_id) REFERENCES channels(channel_id)
                ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS channel_memory (
            memory_id TEXT PRIMARY KEY,
            channel_id TEXT NOT NULL,
            kind TEXT NOT NULL,
            content TEXT NOT NULL,
            source_ref TEXT,
            created_at TEXT NOT NULL,
            FOREIGN KEY (channel_id) REFERENCES channels(channel_id)
                ON DELETE CASCADE
        );

        CREATE INDEX IF NOT EXISTS idx_channel_memory_channel
            ON channel_memory(channel_id, kind);

        CREATE TABLE IF NOT EXISTS platform_audit (
            audit_id TEXT PRIMARY KEY,
            channel_id TEXT,
            actor TEXT NOT NULL,
            action TEXT NOT NULL,
            target TEXT NOT NULL,
            result TEXT NOT NULL,
            detail TEXT NOT NULL DEFAULT '{}',
            created_at TEXT NOT NULL
        );

        CREATE INDEX IF NOT EXISTS idx_platform_audit_channel
            ON platform_audit(channel_id, created_at);
        """,
    ),
    (
        2,
        """
        CREATE TABLE IF NOT EXISTS workers (
            worker_id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            capabilities TEXT NOT NULL DEFAULT '[]',
            status TEXT NOT NULL DEFAULT 'ONLINE',
            registered_at TEXT NOT NULL,
            last_heartbeat TEXT NOT NULL,
            meta TEXT NOT NULL DEFAULT '{}'
        );

        CREATE TABLE IF NOT EXISTS platform_jobs (
            job_id TEXT PRIMARY KEY,
            channel_id TEXT,
            kind TEXT NOT NULL,
            payload TEXT NOT NULL DEFAULT '{}',
            status TEXT NOT NULL DEFAULT 'QUEUED',
            attempts INTEGER NOT NULL DEFAULT 0,
            max_attempts INTEGER NOT NULL DEFAULT 3,
            priority INTEGER NOT NULL DEFAULT 0,
            available_at TEXT NOT NULL,
            lease_expires_at TEXT,
            worker_id TEXT,
            idempotency_key TEXT UNIQUE,
            error TEXT,
            result TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            FOREIGN KEY (channel_id) REFERENCES channels(channel_id)
                ON DELETE CASCADE
        );

        CREATE INDEX IF NOT EXISTS idx_jobs_status
            ON platform_jobs(status, available_at);
        CREATE INDEX IF NOT EXISTS idx_jobs_channel
            ON platform_jobs(channel_id, created_at);

        CREATE TABLE IF NOT EXISTS platform_job_events (
            event_id TEXT PRIMARY KEY,
            job_id TEXT NOT NULL,
            event_type TEXT NOT NULL,
            detail TEXT NOT NULL DEFAULT '{}',
            created_at TEXT NOT NULL,
            FOREIGN KEY (job_id) REFERENCES platform_jobs(job_id)
                ON DELETE CASCADE
        );

        CREATE INDEX IF NOT EXISTS idx_platform_job_events_job
            ON platform_job_events(job_id, created_at);
        """,
    ),
    (
        3,
        """
        CREATE TABLE IF NOT EXISTS research_documents (
            document_id TEXT PRIMARY KEY,
            channel_id TEXT NOT NULL,
            title TEXT NOT NULL,
            uri TEXT NOT NULL DEFAULT '',
            publisher TEXT,
            published_at TEXT,
            retrieved_at TEXT NOT NULL,
            kind TEXT NOT NULL,
            checksum TEXT NOT NULL,
            text TEXT NOT NULL,
            meta TEXT NOT NULL DEFAULT '{}',
            FOREIGN KEY (channel_id) REFERENCES channels(channel_id)
                ON DELETE CASCADE,
            UNIQUE (channel_id, checksum)
        );

        CREATE INDEX IF NOT EXISTS idx_research_docs_channel
            ON research_documents(channel_id, retrieved_at);

        CREATE VIRTUAL TABLE IF NOT EXISTS research_fts USING fts5(
            document_id UNINDEXED,
            channel_id UNINDEXED,
            title,
            body,
            tokenize = 'unicode61'
        );

        CREATE TABLE IF NOT EXISTS research_claims (
            claim_id TEXT PRIMARY KEY,
            channel_id TEXT NOT NULL,
            document_id TEXT NOT NULL,
            statement TEXT NOT NULL,
            claim_type TEXT NOT NULL,
            confidence REAL NOT NULL DEFAULT 0.5,
            notes TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            FOREIGN KEY (channel_id) REFERENCES channels(channel_id)
                ON DELETE CASCADE,
            FOREIGN KEY (document_id) REFERENCES research_documents(document_id)
                ON DELETE CASCADE
        );

        CREATE INDEX IF NOT EXISTS idx_research_claims_channel
            ON research_claims(channel_id, claim_type);

        CREATE TABLE IF NOT EXISTS content_projects (
            project_id TEXT PRIMARY KEY,
            channel_id TEXT NOT NULL,
            title TEXT NOT NULL,
            topic TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'DISCOVERY',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            FOREIGN KEY (channel_id) REFERENCES channels(channel_id)
                ON DELETE CASCADE
        );

        CREATE INDEX IF NOT EXISTS idx_content_projects_channel
            ON content_projects(channel_id, status);

        CREATE TABLE IF NOT EXISTS scripts (
            script_id TEXT PRIMARY KEY,
            channel_id TEXT NOT NULL,
            project_id TEXT NOT NULL,
            title TEXT NOT NULL,
            format TEXT NOT NULL,
            version INTEGER NOT NULL,
            status TEXT NOT NULL,
            body TEXT NOT NULL,
            word_count INTEGER NOT NULL,
            estimated_seconds INTEGER NOT NULL,
            created_at TEXT NOT NULL,
            FOREIGN KEY (channel_id) REFERENCES channels(channel_id)
                ON DELETE CASCADE,
            FOREIGN KEY (project_id) REFERENCES content_projects(project_id)
                ON DELETE CASCADE,
            UNIQUE (project_id, version)
        );

        CREATE TABLE IF NOT EXISTS script_claim_links (
            script_id TEXT NOT NULL,
            channel_id TEXT NOT NULL,
            claim_id TEXT NOT NULL,
            scene_index INTEGER NOT NULL,
            PRIMARY KEY (script_id, claim_id, scene_index),
            FOREIGN KEY (script_id) REFERENCES scripts(script_id)
                ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS trend_observations (
            observation_id TEXT PRIMARY KEY,
            channel_id TEXT NOT NULL,
            topic TEXT NOT NULL,
            signal TEXT NOT NULL,
            value REAL NOT NULL,
            observed_at TEXT NOT NULL,
            source TEXT NOT NULL,
            meta TEXT NOT NULL DEFAULT '{}',
            FOREIGN KEY (channel_id) REFERENCES channels(channel_id)
                ON DELETE CASCADE
        );

        CREATE INDEX IF NOT EXISTS idx_trend_channel_topic
            ON trend_observations(channel_id, topic, observed_at);
        """,
    ),
    (
        4,
        """
        CREATE TABLE IF NOT EXISTS assets (
            asset_id TEXT PRIMARY KEY,
            channel_id TEXT NOT NULL,
            kind TEXT NOT NULL,
            path TEXT NOT NULL,
            sha256 TEXT NOT NULL,
            byte_size INTEGER NOT NULL,
            licence TEXT NOT NULL DEFAULT 'UNKNOWN',
            source TEXT NOT NULL DEFAULT '',
            meta TEXT NOT NULL DEFAULT '{}',
            created_at TEXT NOT NULL,
            FOREIGN KEY (channel_id) REFERENCES channels(channel_id)
                ON DELETE CASCADE
        );

        CREATE INDEX IF NOT EXISTS idx_assets_channel
            ON assets(channel_id, kind);

        CREATE TABLE IF NOT EXISTS timelines (
            timeline_id TEXT PRIMARY KEY,
            channel_id TEXT NOT NULL,
            project_id TEXT NOT NULL,
            spec TEXT NOT NULL,
            duration_seconds REAL NOT NULL,
            created_at TEXT NOT NULL,
            FOREIGN KEY (channel_id) REFERENCES channels(channel_id)
                ON DELETE CASCADE,
            FOREIGN KEY (project_id) REFERENCES content_projects(project_id)
                ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS renders (
            render_id TEXT PRIMARY KEY,
            channel_id TEXT NOT NULL,
            project_id TEXT NOT NULL,
            path TEXT NOT NULL,
            status TEXT NOT NULL,
            duration_seconds REAL,
            width INTEGER,
            height INTEGER,
            has_audio INTEGER,
            quality_report TEXT,
            created_at TEXT NOT NULL,
            FOREIGN KEY (channel_id) REFERENCES channels(channel_id)
                ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS model_registry (
            model_id TEXT PRIMARY KEY,
            channel_id TEXT,
            name TEXT NOT NULL,
            task TEXT NOT NULL,
            engine TEXT NOT NULL,
            version TEXT NOT NULL,
            path TEXT,
            status TEXT NOT NULL DEFAULT 'AVAILABLE',
            evaluation TEXT NOT NULL DEFAULT '{}',
            active INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS publications (
            publication_id TEXT PRIMARY KEY,
            channel_id TEXT NOT NULL,
            project_id TEXT NOT NULL,
            render_id TEXT,
            status TEXT NOT NULL,
            approved_by TEXT,
            approved_at TEXT,
            scheduled_for TEXT,
            published_at TEXT,
            youtube_video_id TEXT,
            payload TEXT NOT NULL DEFAULT '{}',
            error TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            FOREIGN KEY (channel_id) REFERENCES channels(channel_id)
                ON DELETE CASCADE,
            UNIQUE (channel_id, project_id)
        );

        CREATE TABLE IF NOT EXISTS analytics_metrics (
            metric_id TEXT PRIMARY KEY,
            channel_id TEXT NOT NULL,
            video_id TEXT NOT NULL,
            metric TEXT NOT NULL,
            value REAL NOT NULL,
            collected_at TEXT NOT NULL,
            window_start TEXT,
            window_end TEXT,
            definition TEXT NOT NULL DEFAULT '',
            source TEXT NOT NULL,
            FOREIGN KEY (channel_id) REFERENCES channels(channel_id)
                ON DELETE CASCADE,
            UNIQUE (channel_id, video_id, metric, collected_at)
        );

        CREATE INDEX IF NOT EXISTS idx_analytics_channel_metric
            ON analytics_metrics(channel_id, metric, collected_at);
        """,
    ),
    (
        5,
        """
        -- Manual publishing mode: one durable publishing package per
        -- channel and project, delivered to Telegram and published by a
        -- human. Additive only; the publications table is untouched.
        CREATE TABLE IF NOT EXISTS publishing_packages (
            package_id TEXT PRIMARY KEY,
            channel_id TEXT NOT NULL,
            project_id TEXT NOT NULL,
            publication_id TEXT NOT NULL,
            render_id TEXT,
            status TEXT NOT NULL,
            channel_slug TEXT NOT NULL,
            channel_name TEXT NOT NULL,
            intended_channel TEXT NOT NULL DEFAULT '',
            title TEXT NOT NULL DEFAULT '',
            description TEXT NOT NULL DEFAULT '',
            hashtags TEXT NOT NULL DEFAULT '[]',
            tags TEXT NOT NULL DEFAULT '[]',
            category_id TEXT NOT NULL DEFAULT '',
            category_name TEXT NOT NULL DEFAULT '',
            playlist TEXT NOT NULL DEFAULT '',
            recommended_publish_at TEXT,
            sources TEXT NOT NULL DEFAULT '[]',
            disclosures TEXT NOT NULL DEFAULT '[]',
            duration_seconds REAL,
            width INTEGER,
            height INTEGER,
            video_path TEXT NOT NULL DEFAULT '',
            thumbnail_path TEXT,
            video_bytes INTEGER,
            thumbnail_bytes INTEGER,
            video_sha256 TEXT,
            thumbnail_sha256 TEXT,
            delivery_method TEXT,
            delivery_links TEXT NOT NULL DEFAULT '[]',
            video_message_id INTEGER,
            thumbnail_photo_message_id INTEGER,
            thumbnail_document_message_id INTEGER,
            text_message_ids TEXT NOT NULL DEFAULT '[]',
            delivery_attempts INTEGER NOT NULL DEFAULT 0,
            delivered_at TEXT,
            manual_published_at TEXT,
            youtube_url TEXT,
            error TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            FOREIGN KEY (channel_id) REFERENCES channels(channel_id)
                ON DELETE CASCADE,
            UNIQUE (channel_id, project_id)
        );

        CREATE INDEX IF NOT EXISTS idx_publishing_packages_channel
            ON publishing_packages(channel_id, created_at);
        CREATE INDEX IF NOT EXISTS idx_publishing_packages_status
            ON publishing_packages(status);
        """,
    ),
    (
        6,
        """
        -- R2 media lifecycle, Telegram confirmation and YouTube registration.
        ALTER TABLE publishing_packages ADD COLUMN retention_deadline TEXT;
        ALTER TABLE publishing_packages ADD COLUMN cleanup_status TEXT NOT NULL DEFAULT 'none';
        ALTER TABLE publishing_packages ADD COLUMN cleanup_error TEXT;
        ALTER TABLE publishing_packages ADD COLUMN cleanup_attempts INTEGER NOT NULL DEFAULT 0;
        ALTER TABLE publishing_packages ADD COLUMN last_cleanup_at TEXT;
        ALTER TABLE publishing_packages ADD COLUMN last_warning_at TEXT;
        ALTER TABLE publishing_packages ADD COLUMN warning_level TEXT;
        ALTER TABLE publishing_packages ADD COLUMN published_confirmed_at TEXT;
        ALTER TABLE publishing_packages ADD COLUMN confirmed_by TEXT;
        ALTER TABLE publishing_packages ADD COLUMN confirmation_message_id INTEGER;

        CREATE TABLE IF NOT EXISTS r2_cleanup_state (
            package_id TEXT PRIMARY KEY,
            channel_id TEXT NOT NULL,
            cleanup_status TEXT NOT NULL DEFAULT 'none',
            attempts INTEGER NOT NULL DEFAULT 0,
            error TEXT,
            completed_at TEXT,
            last_attempt_at TEXT,
            FOREIGN KEY (package_id) REFERENCES publishing_packages(package_id)
                ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS youtube_url_registrations (
            registration_id TEXT PRIMARY KEY,
            channel_id TEXT NOT NULL,
            package_id TEXT NOT NULL,
            youtube_url TEXT NOT NULL,
            video_id TEXT NOT NULL,
            registered_by TEXT NOT NULL,
            registered_at TEXT NOT NULL,
            corrected_from TEXT,
            verification_status TEXT NOT NULL DEFAULT 'pending',
            verified_at TEXT,
            verification_error TEXT,
            audit_note TEXT NOT NULL DEFAULT '',
            FOREIGN KEY (channel_id) REFERENCES channels(channel_id)
                ON DELETE CASCADE,
            FOREIGN KEY (package_id) REFERENCES publishing_packages(package_id)
                ON DELETE CASCADE
        );

        CREATE INDEX IF NOT EXISTS idx_youtube_reg_channel
            ON youtube_url_registrations(channel_id, registered_at);

        CREATE TABLE IF NOT EXISTS youtube_performance_snapshots (
            snapshot_id TEXT PRIMARY KEY,
            channel_id TEXT NOT NULL,
            video_id TEXT NOT NULL,
            package_id TEXT,
            collected_at TEXT NOT NULL,
            source TEXT NOT NULL,
            metrics TEXT NOT NULL DEFAULT '{}',
            FOREIGN KEY (channel_id) REFERENCES channels(channel_id)
                ON DELETE CASCADE
        );

        CREATE INDEX IF NOT EXISTS idx_youtube_snap_channel_video
            ON youtube_performance_snapshots(channel_id, video_id, collected_at);

        CREATE TABLE IF NOT EXISTS learning_recommendations (
            recommendation_id TEXT PRIMARY KEY,
            channel_id TEXT NOT NULL,
            created_at TEXT NOT NULL,
            evidence TEXT NOT NULL DEFAULT '{}',
            recommendation TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'proposed',
            FOREIGN KEY (channel_id) REFERENCES channels(channel_id)
                ON DELETE CASCADE
        );
        """,
    ),
    (
        7,
        """
        ALTER TABLE research_claims ADD COLUMN original_claim_type TEXT;
        ALTER TABLE research_claims ADD COLUMN override_id TEXT;
        """,
    ),
]

LATEST_VERSION = MIGRATIONS[-1][0]
