-- Persistent TB deployment alerts
-- Run once against guionbotdb before deploying the updated bot.

CREATE TABLE IF NOT EXISTS `tb_alert_state` (
  `id` bigint(20) NOT NULL AUTO_INCREMENT,
  `guild_id` varchar(24) NOT NULL,
  `tb_id` varchar(64) NOT NULL,
  `tb_round` tinyint(4) NOT NULL,
  `zone_id` varchar(128) NOT NULL,
  `threshold_m` int(10) unsigned NOT NULL DEFAULT 30,
  `alert_sent` tinyint(1) NOT NULL DEFAULT 0,
  `alert_version` int(10) unsigned NOT NULL DEFAULT 1,
  `created_at` timestamp NOT NULL DEFAULT current_timestamp(),
  `updated_at` timestamp NOT NULL DEFAULT current_timestamp() ON UPDATE current_timestamp(),
  PRIMARY KEY (`id`),
  UNIQUE KEY `uq_tb_alert_zone_round` (`guild_id`,`tb_id`,`tb_round`,`zone_id`),
  KEY `idx_tb_alert_active` (`guild_id`,`alert_sent`),
  CONSTRAINT `fk_tb_alert_state_guild`
    FOREIGN KEY (`guild_id`) REFERENCES `guild_bots` (`guild_id`) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8 COLLATE=utf8_general_ci;

CREATE TABLE IF NOT EXISTS `tb_alert_config` (
  `guild_id` varchar(24) NOT NULL,
  `default_threshold_m` int(10) unsigned NOT NULL DEFAULT 30,
  PRIMARY KEY (`guild_id`),
  CONSTRAINT `fk_tb_alert_config_guild`
    FOREIGN KEY (`guild_id`) REFERENCES `guild_bots` (`guild_id`) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8 COLLATE=utf8_general_ci;

CREATE TABLE IF NOT EXISTS `tb_alert_recipients` (
  `alert_id` bigint(20) NOT NULL,
  `user_id` bigint(20) NOT NULL,
  `message_id` bigint(20) DEFAULT NULL,
  PRIMARY KEY (`alert_id`,`user_id`),
  KEY `idx_tb_alert_recipient_user` (`user_id`),
  CONSTRAINT `fk_tb_alert_recipient_state`
    FOREIGN KEY (`alert_id`) REFERENCES `tb_alert_state` (`id`) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8 COLLATE=utf8_general_ci;
