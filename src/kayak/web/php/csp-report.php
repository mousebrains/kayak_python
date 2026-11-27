<?php
declare(strict_types=1);
/**
 * CSP violation report sink.
 *
 * Browsers POST CSP violation reports here when the kayak vhost's
 * `Content-Security-Policy` header carries `report-uri /csp-report.php`.
 * Both CSP v1 payloads (`{"csp-report": {...}}`) and Reporting API v2
 * payloads (arrays of `{"type":"csp-violation","body":{...}}`) are accepted.
 *
 * Each parsed report becomes one JSON-per-line entry at the path
 * `Config::str('csp_log_path')` resolves to (default
 * `/home/pat/logs/csp.log`, a www-data-writable path inside the PHP
 * open_basedir via ACL). Rotated weekly by /etc/logrotate.d/kayak-csp;
 * harvested into the release directory by ../../logs/syncit.
 *
 * Anonymous + disk-appending, so every dimension is bounded: reports per
 * request, bytes per field, and total log size (see csp_report.php).
 */

require_once __DIR__ . '/includes/config.php';
require_once __DIR__ . '/includes/csp_report.php';

if (($_SERVER['REQUEST_METHOD'] ?? '') !== 'POST') {
    http_response_code(405);
    header('Allow: POST');
    exit;
}

// nginx caps the body (client_max_body_size on this location); the read
// cap here is a second bound. Parsing + per-request / per-field bounds
// live in includes/csp_report.php (hardening review 2026-11-27).
$body = file_get_contents('php://input', false, null, 0, 16384);
$lines = is_string($body) && $body !== ''
    ? csp_report_lines(
        $body,
        is_string($_SERVER['REMOTE_ADDR'] ?? null) ? $_SERVER['REMOTE_ADDR'] : '-',
        is_string($_SERVER['HTTP_USER_AGENT'] ?? null) ? $_SERVER['HTTP_USER_AGENT'] : '-',
        date('c'),
    )
    : [];

csp_report_append(
    Config::str('csp_log_path', '/home/pat/logs/csp.log'),
    $lines,
    Config::int('csp_log_max_bytes', CSP_REPORT_DEFAULT_MAX_LOG_BYTES),
);

http_response_code(204);
