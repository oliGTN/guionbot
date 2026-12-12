-- Final cleanup: run only after every running GuionBot instance uses
-- guild_task_schedule for RPC refresh state.
ALTER TABLE guild_bots DROP COLUMN IF EXISTS latest_update;
