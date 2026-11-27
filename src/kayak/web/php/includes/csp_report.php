<?php

declare(strict_types=1);

/**
 * CSP violation report parsing + bounded logging for csp-report.php.
 *
 * Split out of the endpoint (hardening review 2026-11-27) so the bounds
 * are unit-testable. The endpoint is anonymous and appends to disk, and
 * the original version amplified: a 16 KB Reporting-API body of `[[],[],…]`
 * (~5,400 empty elements) became ~5,400 log lines, each repeating the
 * full User-Agent — ~17 MB written per request, enough to fill the root
 * filesystem in minutes at the nginx per-IP rate. Bounds applied here:
 *
 *   - at most CSP_REPORT_MAX_REPORTS reports per request;
 *   - a report must name a violated/effective directive or a blocked URI
 *     (empty / junk elements are dropped);
 *   - every field is a scalar truncated to CSP_REPORT_MAX_FIELD bytes
 *     (nested arrays/objects become null);
 *   - csp_report_append() refuses to write once the log reaches its byte
 *     cap, so the worst case is a full-but-bounded log until logrotate.
 */

const CSP_REPORT_MAX_REPORTS = 5;
const CSP_REPORT_MAX_FIELD   = 256;
/** Default cap for csp.log; override with Config int `csp_log_max_bytes`. */
const CSP_REPORT_DEFAULT_MAX_LOG_BYTES = 50 * 1024 * 1024;

/**
 * Coerce an untrusted report value to a bounded scalar.
 * Strings are cut to CSP_REPORT_MAX_FIELD bytes (json_encode later
 * substitutes any UTF-8 sequence the cut splits); ints pass through;
 * anything else (arrays, objects, floats, bools) becomes null.
 */
function _csp_report_field(mixed $v): string|int|null
{
    if (is_string($v)) {
        return strlen($v) > CSP_REPORT_MAX_FIELD ? substr($v, 0, CSP_REPORT_MAX_FIELD) : $v;
    }
    if (is_int($v)) {
        return $v;
    }
    return null;
}

/**
 * First present key among $keys in $r, bounded via _csp_report_field().
 *
 * @param array<mixed> $r
 * @param list<string> $keys
 */
function _csp_report_pick(array $r, array $keys): string|int|null
{
    foreach ($keys as $k) {
        if (array_key_exists($k, $r) && $r[$k] !== null) {
            return _csp_report_field($r[$k]);
        }
    }
    return null;
}

/**
 * Turn a raw request body into at most CSP_REPORT_MAX_REPORTS JSON lines.
 * Accepts CSP Level 1 (`{"csp-report": {...}}`) and Reporting API v2
 * (list of `{"type": "csp-violation", "body": {...}}`) payloads. Returns
 * [] for anything unparseable or with no actionable report.
 *
 * @return list<string>
 */
function csp_report_lines(string $body, string $ip, string $ua, string $ts): array
{
    $decoded = json_decode($body, true);
    if (!is_array($decoded)) {
        return [];
    }

    $reports = [];
    if (isset($decoded['csp-report']) && is_array($decoded['csp-report'])) {
        $reports[] = $decoded['csp-report'];
    } elseif (array_is_list($decoded)) {
        foreach ($decoded as $entry) {
            if (!is_array($entry)) {
                continue;
            }
            $inner = $entry['body'] ?? $entry;
            if (is_array($inner)) {
                $reports[] = $inner;
            }
        }
    }

    $ua    = _csp_report_field($ua);
    $lines = [];
    foreach ($reports as $r) {
        $source_file = _csp_report_pick($r, ['source-file', 'sourceFile']);
        // Drop reports injected by browser extensions / sandboxed eval — those
        // come from code outside our pages and aren't actionable. Modern Chrome
        // / Edge truncate the source-file value to the bare scheme (no `://…`),
        // so accept either form. (The pre-2026-11-27 pattern required `//`
        // directly after `-extension`, so full `moz-extension://…` URLs
        // slipped through; `:` is what follows the scheme name.)
        if (is_string($source_file) && (
            $source_file === 'sandbox eval code'
            || preg_match('#^(?:chrome|moz|safari|safari-web|edge|ms-browser)-extension(?::|$)#', $source_file) === 1
        )) {
            continue;
        }

        $violated  = _csp_report_pick($r, ['violated-directive', 'effectiveDirective']);
        $effective = _csp_report_pick($r, ['effective-directive']);
        $blocked   = _csp_report_pick($r, ['blocked-uri', 'blockedURL']);
        // A report that names neither a directive nor a blocked resource is
        // not actionable — and `[]` elements were the amplification vector.
        if (!is_string($violated) && !is_string($effective) && !is_string($blocked)) {
            continue;
        }

        $line = json_encode([
            'ts'           => $ts,
            'ip'           => _csp_report_field($ip),
            'ua'           => $ua,
            'document_uri' => _csp_report_pick($r, ['document-uri', 'documentURL']),
            'referrer'     => _csp_report_pick($r, ['referrer']),
            'violated'     => $violated,
            'effective'    => $effective,
            'blocked'      => $blocked,
            'source_file'  => $source_file,
            'line'         => _csp_report_pick($r, ['line-number', 'lineNumber']),
        ], JSON_UNESCAPED_SLASHES | JSON_INVALID_UTF8_SUBSTITUTE);
        if ($line !== false) {
            $lines[] = $line;
        }
        if (count($lines) >= CSP_REPORT_MAX_REPORTS) {
            break;
        }
    }
    return $lines;
}

/**
 * Append $lines to $path unless the file has reached $max_bytes.
 * Returns true if written. Deliberately silent when capped (no
 * error_log per request — that would just move the disk-fill into the
 * PHP-FPM log); the _internal dashboard shows the log going quiet.
 *
 * @param list<string> $lines
 */
function csp_report_append(string $path, array $lines, int $max_bytes): bool
{
    if ($lines === []) {
        return false;
    }
    clearstatcache(true, $path);
    $size = @filesize($path);
    if (is_int($size) && $size >= $max_bytes) {
        return false;
    }
    return @file_put_contents($path, implode("\n", $lines) . "\n", FILE_APPEND | LOCK_EX) !== false;
}
