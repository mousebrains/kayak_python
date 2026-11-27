<?php
declare(strict_types=1);
/**
 * Source-URL helper for submission forms (contact / comment / propose).
 *
 * The "source URL" is the page the user was on when they clicked the link
 * that led them to the form. Captured from HTTP_REFERER on the initial GET,
 * stashed into a hidden form input, and round-tripped through the POST so
 * the maintainer's notification email and the change_request row can
 * record what page triggered the submission.
 *
 * Both GET and POST go through sanitize_source_url() so a tampered hidden
 * input cannot splice email headers or leak cross-origin URLs.
 */

/**
 * Sanitize a candidate source URL. Returns '' when unusable.
 *
 *   - strips values > 2048 chars
 *   - rejects any control char, space, DEL or backslash anywhere: CR/LF/NUL
 *     would splice the email header (the value is emailed unescaped in a
 *     plain-text body); browsers strip TAB/LF/CR and read `\` as `/` per the
 *     WHATWG URL spec, so those would let a javascript:/data: URI slip the
 *     scheme check, or turn `/\evil.example` into `//evil.example`
 *   - rejects any non-http(s) scheme (javascript:, data:, …) so a tampered
 *     hidden field can't store a clickable XSS URI for the maintainer review UI
 *   - accepts relative paths only as "/path…" (exactly one leading slash,
 *     e.g. "/description.php?id=42")
 *   - an absolute URL must be scheme://host… and its host must match the
 *     current request's host (same-origin). A scheme without `//`, like
 *     "http:evil.example", has no host for parse_url, but a browser on an
 *     https page resolves it to http://evil.example, so it is rejected.
 *
 * Hardening review 2026-11-27: `/\host`, `\\host`, `\/host` and `http:host`
 * were all accepted and rendered as maintainer-facing hrefs.
 */
function sanitize_source_url(string $raw): string {
    $raw = trim($raw);
    if ($raw === '') return '';
    if (strlen($raw) > 2048) return '';
    if (preg_match('/[\x00-\x20\x7f\\\\]/', $raw) === 1) return '';
    $parts = @parse_url($raw);
    if ($parts === false) return '';
    // Reject non-http(s) schemes (javascript:, data:, vbscript:, …). parse_url
    // gives these no host, so they would otherwise slip through the relative-path
    // branch below. parse_url does not case-fold, so lowercase before comparing.
    $scheme = strtolower($parts['scheme'] ?? '');
    if ($scheme !== '' && $scheme !== 'http' && $scheme !== 'https') return '';
    $host = $parts['host'] ?? '';
    if ($host === '') {
        // Relative: no scheme, and exactly one leading slash.
        if ($scheme !== '') return '';
        return preg_match('#^/(?!/)#', $raw) === 1 ? $raw : '';
    }
    if (preg_match('#^https?://#i', $raw) !== 1) return '';
    // HTTP_HOST carries "host:port" when the port is non-default; parse_url
    // returns them separately. Strip the :port before comparing.
    $self_host = (string)($_SERVER['HTTP_HOST'] ?? '');
    $self_host = preg_replace('/:\d+$/', '', $self_host);
    if (strcasecmp($host, (string)$self_host) !== 0) return '';
    return $raw;
}

/**
 * Pull a source URL for the initial GET render of a form page.
 * $self_path is the path of the form itself (e.g. "/contact.php") — a
 * referrer matching that path is dropped so a reload-from-form doesn't
 * overwrite the original source.
 */
function source_url_from_referrer(string $self_path): string {
    $ref = sanitize_source_url((string)($_SERVER['HTTP_REFERER'] ?? ''));
    if ($ref === '') return '';
    $ref_parts = @parse_url($ref);
    $path = $ref_parts['path'] ?? '';
    if ($path === $self_path) return '';
    return $ref;
}
