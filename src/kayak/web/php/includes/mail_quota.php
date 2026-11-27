<?php

declare(strict_types=1);

/**
 * Global caps on anonymous-triggered outbound mail (login magic links,
 * contact form), backed by the mail_send_log table (migration 0080).
 *
 * Hardening review 2026-11-27: both endpoints let anyone make the site
 * send mail through its Gmail relay. Per-email / per-IP throttles existed
 * for login only, and nothing capped the total, so many IPs (or a
 * captcha-solving service) could exhaust the relay's daily sending quota,
 * which takes magic-link sign-in down for every editor until it resets.
 * These caps bound the total instead: if one trips, that kind of mail
 * pauses for at most the hour/day window, and other kinds are unaffected.
 *
 * Call mail_quota_take() immediately before a send that will really
 * happen (NOT before per-user throttles), so throttled or banned requests
 * never consume the shared budget.
 *
 * Observed real volume (2026-09..11): <= 1 magic link/hour, ~1 contact
 * message/month, so the defaults leave orders of magnitude of headroom.
 * Overridable via Config ints `mail_cap_<kind>_hour`, `_day`, `_ip_day`.
 */

require_once __DIR__ . '/config.php';

/**
 * kind => [per-hour global, per-day global, per-day per-IP (0 = none)].
 * login's per-IP limit lives in magic_link_under_throttle().
 */
const MAIL_QUOTA_DEFAULT_CAPS = [
    'login'   => [30, 200, 0],
    'contact' => [10, 50, 5],
];

/**
 * @return array{0: int, 1: int, 2: int}  [hour, day, ip_day]
 */
function mail_quota_caps(string $kind): array
{
    if (!array_key_exists($kind, MAIL_QUOTA_DEFAULT_CAPS)) {
        throw new InvalidArgumentException("mail_quota: unknown kind '$kind'");
    }
    [$hour, $day, $ip_day] = MAIL_QUOTA_DEFAULT_CAPS[$kind];
    return [
        Config::int("mail_cap_{$kind}_hour", $hour),
        Config::int("mail_cap_{$kind}_day", $day),
        Config::int("mail_cap_{$kind}_ip_day", $ip_day),
    ];
}

/** COUNT(*) of $kind rows newer than the SQLite modifier $window ('-1 hour'). */
function _mail_quota_count(PDO $db, string $kind, string $window, ?string $ip = null): int
{
    $sql = "SELECT COUNT(*) FROM mail_send_log WHERE kind = ? AND created_at > datetime('now', ?)";
    $args = [$kind, $window];
    if ($ip !== null) {
        $sql .= ' AND ip = ?';
        $args[] = $ip;
    }
    $stmt = $db->prepare($sql);
    $stmt->execute($args);
    return (int)$stmt->fetchColumn();
}

/**
 * Reserve one send of $kind for $ip. Returns true (and records the send)
 * when every cap has room, false when any is reached. Check + insert run
 * in one BEGIN IMMEDIATE transaction, so concurrent requests cannot both
 * slip under a cap. Must not be called inside an open transaction.
 */
function mail_quota_take(PDO $db, string $kind, string $ip): bool
{
    [$hour_cap, $day_cap, $ip_day_cap] = mail_quota_caps($kind);

    $db->exec('BEGIN IMMEDIATE');
    try {
        $over = null;
        if (_mail_quota_count($db, $kind, '-1 hour') >= $hour_cap) {
            $over = "hourly cap $hour_cap";
        } elseif (_mail_quota_count($db, $kind, '-1 day') >= $day_cap) {
            $over = "daily cap $day_cap";
        } elseif ($ip_day_cap > 0 && $ip !== ''
                  && _mail_quota_count($db, $kind, '-1 day', $ip) >= $ip_day_cap) {
            $over = "per-IP daily cap $ip_day_cap";
        }
        if ($over !== null) {
            $db->exec('ROLLBACK');
            error_log("mail_quota: refused $kind send ($over reached) ip=$ip");
            return false;
        }
        $stmt = $db->prepare('INSERT INTO mail_send_log (kind, ip) VALUES (?, ?)');
        $stmt->execute([$kind, $ip === '' ? null : substr($ip, 0, 45)]);
        $db->exec('COMMIT');
        return true;
    } catch (Throwable $e) {
        $db->exec('ROLLBACK');
        throw $e;
    }
}
