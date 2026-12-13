-- One-time migration: TB output role names -> Discord role IDs.
-- Add the new ID column first. Keep the old name column temporarily so
-- existing role names can be looked up on Discord and mapped per guild.
ALTER TABLE guild_bot_infos
    ADD COLUMN tbRoleOut_id BIGINT(20) DEFAULT 0 AFTER tbChanEnd_id;

-- After filling tbRoleOut_id for every guild, remove the legacy name column:
-- ALTER TABLE guild_bot_infos DROP COLUMN tbRoleOut;
