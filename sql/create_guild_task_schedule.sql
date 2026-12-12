-- Guild task scheduling state.
-- guild_bots.period remains the single interval configuration for every task.
-- Run once during deployment, before starting the updated bot.

CREATE TABLE IF NOT EXISTS guild_task_schedule (
    guild_id VARCHAR(24) NOT NULL,
    task_name VARCHAR(32) NOT NULL,
    last_run_at DATETIME DEFAULT NULL,
    last_success_at DATETIME DEFAULT NULL,
    next_run_at DATETIME DEFAULT NULL,
    task_state ENUM('pending','active','inactive','error') NOT NULL DEFAULT 'pending',
    last_error TEXT DEFAULT NULL,
    PRIMARY KEY (guild_id, task_name),
    KEY idx_guild_task_due (task_name, next_run_at),
    CONSTRAINT fk_guild_task_schedule_guild
        FOREIGN KEY (guild_id) REFERENCES guild_bots(guild_id)
        ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8 COLLATE=utf8_general_ci;

-- Also upgrade a table created by an earlier draft of this migration.
ALTER TABLE guild_task_schedule
    ADD COLUMN IF NOT EXISTS task_state ENUM('pending','active','inactive','error') NOT NULL DEFAULT 'pending' AFTER next_run_at;

-- Preserve existing RPC refresh history and cadence.
INSERT IGNORE INTO guild_task_schedule
    (guild_id, task_name, last_success_at, next_run_at)
SELECT
    guild_id,
    'rpc_refresh',
    latest_update,
    DATE_ADD(latest_update, INTERVAL period MINUTE)
FROM guild_bots;

-- Create separate status records for the other tasks.
INSERT IGNORE INTO guild_task_schedule (guild_id, task_name, next_run_at)
SELECT guild_id, task_name, CURRENT_TIMESTAMP
FROM guild_bots
CROSS JOIN (
    SELECT 'tb_status' AS task_name
    UNION ALL SELECT 'tb_alerts'
    UNION ALL SELECT 'tb_platoons'
    UNION ALL SELECT 'tw_status'
    UNION ALL SELECT 'guild_logs'
) AS task_names;

-- Keep guild_bots.latest_update temporarily for rollback compatibility.
-- Drop it only after every running bot instance has been upgraded, using
-- sql/drop_guild_bots_latest_update.sql.
