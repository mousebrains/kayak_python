-- Migration 0080: mail_send_log (global outbound-mail caps)
--
-- Hardening review 2026-11-27: login.php and contact.php let anonymous
-- visitors trigger outbound mail through the site's Gmail relay. Per-email
-- and per-IP throttles existed for login only, and nothing capped the
-- total, so a botnet (or a captcha-solving service) could burn the Gmail
-- daily sending quota and take magic-link sign-in down for everyone.
-- PHP (includes/mail_quota.php) records one row per anonymous-triggered
-- send here and refuses new sends past global hourly/daily caps per kind.
-- Rows are purged after 7 days by `levels editor-retention`.
--
-- Schema-only (migrations > 0074 are schema-only — no data written).
CREATE TABLE mail_send_log (
	id INTEGER NOT NULL,
	kind VARCHAR(16) NOT NULL,
	ip VARCHAR(45),
	created_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL,
	PRIMARY KEY (id)
);
CREATE INDEX ix_mail_send_log_kind_created_at ON mail_send_log (kind, created_at);
