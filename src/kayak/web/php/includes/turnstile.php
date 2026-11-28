<?php
declare(strict_types=1);
/**
 * Cloudflare Turnstile verification helper.
 *
 * Enabled only when TURNSTILE_SITE_KEY and TURNSTILE_SECRET are both set.
 * When the keys are missing, turnstile_verify() FAILS CLOSED (returns
 * false) unless the config explicitly sets `turnstile_optional: true`
 * (dev / pre-rollout only). Missing keys used to mean "pass", which
 * silently disabled the captcha in production on 2026-06-03 when the
 * secrets.env merge dropped them; a config mistake must now lock the
 * forms instead of opening them.
 *
 * Both keys resolve via Config — the JSON snapshot ONLY (T3.3 Phase 4
 * removed the getenv fallback; the FPM-pool env[TURNSTILE_*] re-export
 * is unread legacy). In production they reach the JSON via the install
 * wrapper's /etc/kayak/secrets.env merge (the unprivileged emit-config
 * render can't read that root-only file — gpt-5.5 take-2, 2026-06-03).
 * The secret is stored plaintext in the JSON because
 * /etc/kayak/runtime-config.json is mode 0640 root:www-data —
 * readable only by root and php-fpm.
 */

require_once __DIR__ . '/config.php';

function turnstile_site_key(): string { return Config::str('turnstile_site_key'); }
function turnstile_secret(): string { return Config::str('turnstile_secret'); }

function turnstile_enabled(): bool {
    return turnstile_site_key() !== '' && turnstile_secret() !== '';
}

/**
 * Explicit opt-out for dev hosts without Turnstile keys. Never set in
 * production: with it off (the default), missing keys reject every
 * captcha-gated submission rather than accepting it.
 */
function turnstile_optional(): bool { return Config::bool('turnstile_optional', false); }

/**
 * Hostname the siteverify response must report: the host of the
 * canonical Config site_url. '' when site_url is unset/unparseable, in
 * which case the hostname check is skipped (logged).
 */
function turnstile_expected_hostname(): string {
    $host = parse_url(Config::str('site_url'), PHP_URL_HOST);
    return is_string($host) ? strtolower($host) : '';
}

/**
 * Judge a decoded siteverify response. Pure (no network) so it is unit
 * testable. Requires success=true AND, when an expected hostname is
 * known, a matching `hostname` field — a token solved on some other
 * site that embeds our public site key must not be accepted here.
 *
 * @param array<mixed> $data
 */
function turnstile_check_result(array $data, string $expected_host): bool {
    if (!(bool)($data['success'] ?? false)) {
        $codes = $data['error-codes'] ?? [];
        error_log('turnstile_verify: success=false error-codes='
                  . (is_array($codes) ? implode(',', $codes) : (string)$codes)
                  . ' hostname=' . (is_string($data['hostname'] ?? null) ? $data['hostname'] : '(none)'));
        return false;
    }
    if ($expected_host === '') {
        error_log('turnstile_verify: site_url has no host; hostname check skipped');
        return true;
    }
    $got = is_string($data['hostname'] ?? null) ? strtolower($data['hostname']) : '';
    if (!hash_equals($expected_host, $got)) {
        error_log('turnstile_verify: hostname mismatch expected=' . $expected_host
                  . ' got=' . ($got === '' ? '(none)' : $got));
        return false;
    }
    return true;
}

/** Emit the <script> tag for the Turnstile client library. */
function turnstile_script_tag(): string {
    if (!turnstile_enabled()) return '';
    return '<script src="https://challenges.cloudflare.com/turnstile/v0/api.js" async defer></script>';
}

/** Emit the captcha widget div for a form. */
function turnstile_widget(): string {
    if (!turnstile_enabled()) return '';
    $key = htmlspecialchars(turnstile_site_key());
    return '<div class="cf-turnstile" data-sitekey="' . $key . '"></div>';
}

/**
 * Verify a Turnstile response against the siteverify endpoint.
 *
 * Returns true if verification succeeds (or keys are missing AND
 * turnstile_optional is set), false otherwise — including when keys are
 * missing without the opt-out (fail closed).
 * On every failure path, logs a detail line via error_log() so the
 * operator can see the upstream error-codes in the PHP-FPM log.
 */
function turnstile_verify(string $response, string $remote_ip): bool {
    if (!turnstile_enabled()) {
        if (turnstile_optional()) return true;
        error_log('turnstile_verify: site key/secret missing and turnstile_optional is off; rejecting (fail closed)');
        return false;
    }
    if ($response === '') {
        error_log('turnstile_verify: empty cf-turnstile-response from client');
        return false;
    }

    $post = http_build_query([
        'secret'   => turnstile_secret(),
        'response' => $response,
        'remoteip' => $remote_ip,
    ]);

    $url = 'https://challenges.cloudflare.com/turnstile/v0/siteverify';

    if (function_exists('curl_init')) {
        $ch = curl_init($url);
        curl_setopt_array($ch, [
            CURLOPT_POST           => true,
            CURLOPT_POSTFIELDS     => $post,
            CURLOPT_RETURNTRANSFER => true,
            CURLOPT_TIMEOUT        => 5,
            CURLOPT_CONNECTTIMEOUT => 3,
            CURLOPT_HTTPHEADER     => ['Content-Type: application/x-www-form-urlencoded'],
        ]);
        $body = curl_exec($ch);
        $err  = curl_error($ch);
        $code = curl_getinfo($ch, CURLINFO_HTTP_CODE);
        curl_close($ch);
        if ($body === false || $body === '') {
            error_log("turnstile_verify: curl failed http=$code err=$err");
            return false;
        }
    } else {
        $ctx = stream_context_create([
            'http' => [
                'method'  => 'POST',
                'header'  => "Content-Type: application/x-www-form-urlencoded\r\n",
                'content' => $post,
                'timeout' => 5,
                'ignore_errors' => true,
            ],
        ]);
        $body = @file_get_contents($url, false, $ctx);
        if ($body === false) {
            error_log('turnstile_verify: file_get_contents failed (check allow_url_fopen + TLS)');
            return false;
        }
    }

    $data = json_decode((string)$body, true);
    if (!is_array($data)) {
        error_log('turnstile_verify: non-JSON response: ' . substr((string)$body, 0, 300));
        return false;
    }
    return turnstile_check_result($data, turnstile_expected_hostname());
}
