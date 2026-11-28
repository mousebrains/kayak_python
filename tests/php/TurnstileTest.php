<?php
declare(strict_types=1);

use PHPUnit\Framework\TestCase;

/**
 * turnstile_site_key() / turnstile_secret() resolve from Config.
 *
 * Phase 4 of T3.3 removed the getenv() fallback — Config::str returns
 * the JSON value or the wrapper's $default. Each test installs a
 * Config fixture via for_test() so the loader doesn't try to read
 * /etc/kayak/runtime-config.json (which would die_500 in-process).
 */
final class TurnstileTest extends TestCase
{
    public static function setUpBeforeClass(): void
    {
        require_once __DIR__ . '/../../src/kayak/web/php/includes/turnstile.php';
    }

    /** @var list<string> Temp JSON files to clean up after each test. */
    private array $tmpFiles = [];

    protected function tearDown(): void
    {
        // Restore bootstrap's empty Config — null'ing the singleton
        // would die_500 the next test class's first Config read.
        Config::install_for_tests([]);
        foreach ($this->tmpFiles as $f) {
            @unlink($f);
        }
        $this->tmpFiles = [];
    }

    /**
     * @param array<string, mixed> $data
     */
    private function _install_fixture(array $data): void
    {
        $tmp = tempnam(sys_get_temp_dir(), 'kayak-turnstile-test-');
        $this->assertNotFalse($tmp);
        $this->tmpFiles[] = $tmp;
        file_put_contents($tmp, json_encode($data));
        Config::for_test($tmp);
    }

    public function testEmptyWhenJsonHasNeitherKey(): void
    {
        // JSON exists but doesn't contain turnstile_* — the wrapper's
        // empty-string default applies and turnstile_enabled() returns false.
        $this->_install_fixture(['site_url' => 'https://example.com/']);
        $this->assertSame('', turnstile_secret());
        $this->assertSame('', turnstile_site_key());
        $this->assertFalse(turnstile_enabled());
    }

    public function testValuesFromJson(): void
    {
        $this->_install_fixture([
            'turnstile_secret'   => 'from-json',
            'turnstile_site_key' => 'site-key-from-json',
        ]);
        $this->assertSame('from-json', turnstile_secret());
        $this->assertSame('site-key-from-json', turnstile_site_key());
        $this->assertTrue(turnstile_enabled());
    }

    public function testEnvIgnoredWhenJsonProvidesValue(): void
    {
        // Phase 4 dropped the env fallback; setting env vars must NOT
        // affect the resolved values.
        $this->_install_fixture([
            'turnstile_secret'   => 'from-json',
            'turnstile_site_key' => 'site-key-from-json',
        ]);
        putenv('TURNSTILE_SECRET=from-env-ignored');
        putenv('TURNSTILE_SITE_KEY=site-key-from-env-ignored');
        try {
            $this->assertSame('from-json', turnstile_secret());
            $this->assertSame('site-key-from-json', turnstile_site_key());
        } finally {
            putenv('TURNSTILE_SECRET');
            putenv('TURNSTILE_SITE_KEY');
        }
    }

    // -----------------------------------------------------------------
    // turnstile_enabled — needs BOTH keys
    // -----------------------------------------------------------------

    public function testEnabledRequiresBothKeys(): void
    {
        $this->_install_fixture(['turnstile_site_key' => 'only-site']);
        $this->assertFalse(turnstile_enabled());

        $this->_install_fixture(['turnstile_secret' => 'only-secret']);
        $this->assertFalse(turnstile_enabled());

        $this->_install_fixture([
            'turnstile_site_key' => 's', 'turnstile_secret' => 'k',
        ]);
        $this->assertTrue(turnstile_enabled());
    }

    // -----------------------------------------------------------------
    // end-to-end: the install wrapper merges secrets.env into the JSON
    // -----------------------------------------------------------------

    public function testWrapperMergedJsonEnablesTurnstile(): void
    {
        // The production shape (gpt-5.5 take-2 review, 2026-06-03): the
        // pat-rendered JSON lacks both turnstile keys (pat can't read
        // /etc/kayak/secrets.env, 0600 root:www-data), the root-owned
        // install wrapper merges them in, and turnstile_enabled() must
        // come out true on the wrapper's output. Before the merge step
        // this exact flow silently disabled captcha in production.
        if (function_exists('posix_geteuid') && posix_geteuid() === 0) {
            self::markTestSkipped('wrapper test hooks are non-root-only');
        }
        $dir = sys_get_temp_dir() . '/kayak-wrapper-' . uniqid('', true);
        $this->assertTrue(mkdir($dir));
        $dest = $dir . '/runtime-config.json';
        $secrets = $dir . '/secrets.env';
        $this->tmpFiles[] = $dest;
        $this->tmpFiles[] = $secrets;
        $this->assertNotFalse(
            file_put_contents($secrets, "TURNSTILE_SITE_KEY=0xSITE\nTURNSTILE_SECRET=0xSECRET\n")
        );

        $wrapper = __DIR__ . '/../../deploy/kayak-install-runtime-config.sh';
        $cmd = 'KAYAK_INSTALL_DEST=' . escapeshellarg($dest)
             . ' KAYAK_INSTALL_SECRETS=' . escapeshellarg($secrets)
             . ' bash ' . escapeshellarg($wrapper) . ' 2>&1';
        $proc = proc_open($cmd, [0 => ['pipe', 'r'], 1 => ['pipe', 'w']], $pipes);
        $this->assertIsResource($proc);
        fwrite($pipes[0], '{"database_path": "/x.db"}');  // pat-shaped: no turnstile keys
        fclose($pipes[0]);
        $out = stream_get_contents($pipes[1]);
        fclose($pipes[1]);
        $rc = proc_close($proc);
        $this->assertSame(0, $rc, is_string($out) ? $out : 'no wrapper output');

        try {
            Config::for_test($dest);
            $this->assertTrue(turnstile_enabled());
            $this->assertSame('0xSECRET', turnstile_secret());
            $this->assertSame('0xSITE', turnstile_site_key());
        } finally {
            @unlink($dest);
            @unlink($secrets);
            @rmdir($dir);
        }
    }

    // -----------------------------------------------------------------
    // turnstile_script_tag / turnstile_widget — gated on enabled
    // -----------------------------------------------------------------

    public function testScriptAndWidgetEmptyWhenDisabled(): void
    {
        $this->_install_fixture([]);
        $this->assertSame('', turnstile_script_tag());
        $this->assertSame('', turnstile_widget());
    }

    public function testScriptTagWhenEnabled(): void
    {
        $this->_install_fixture(['turnstile_site_key' => 's', 'turnstile_secret' => 'k']);
        $tag = turnstile_script_tag();
        $this->assertStringContainsString('<script src="https://challenges.cloudflare.com/turnstile/v0/api.js"', $tag);
        $this->assertStringContainsString('async', $tag);
        $this->assertStringContainsString('defer', $tag);
    }

    public function testWidgetWhenEnabledEscapesSiteKey(): void
    {
        // The sitekey lands in a double-quoted attribute, so a quote in the
        // key must be HTML-escaped.
        $this->_install_fixture([
            'turnstile_site_key' => 'ab"cd', 'turnstile_secret' => 'k',
        ]);
        $widget = turnstile_widget();
        $this->assertStringContainsString('class="cf-turnstile"', $widget);
        $this->assertStringContainsString('data-sitekey="ab&quot;cd"', $widget);
    }

    // -----------------------------------------------------------------
    // turnstile_verify — branches reachable without network
    // -----------------------------------------------------------------

    public function testVerifyFailsClosedWhenKeysMissing(): void
    {
        // No keys and no explicit opt-out → reject. A config mistake
        // (the 2026-06-03 secrets.env merge bug) must lock the forms,
        // not silently disable the captcha.
        $this->_install_fixture([]);
        $this->assertFalse(turnstile_verify('any-token', '1.2.3.4'));
        $this->assertFalse(turnstile_verify('', '1.2.3.4'));

        // Half-configured is still "missing".
        $this->_install_fixture(['turnstile_site_key' => 'only-site']);
        $this->assertFalse(turnstile_verify('any-token', '1.2.3.4'));
    }

    public function testVerifyPassesWhenKeysMissingAndOptional(): void
    {
        // Dev / pre-rollout hosts opt out explicitly.
        $this->_install_fixture(['turnstile_optional' => true]);
        $this->assertTrue(turnstile_optional());
        $this->assertTrue(turnstile_verify('any-token', '1.2.3.4'));
        $this->assertTrue(turnstile_verify('', '1.2.3.4'));
    }

    public function testOptionalDefaultsOff(): void
    {
        $this->_install_fixture([]);
        $this->assertFalse(turnstile_optional());
    }

    public function testOptionalDoesNotBypassWhenEnabled(): void
    {
        // With keys present the opt-out is irrelevant: an empty token
        // still fails before any network call.
        $this->_install_fixture([
            'turnstile_site_key' => 's', 'turnstile_secret' => 'k',
            'turnstile_optional' => true,
        ]);
        $this->assertFalse(turnstile_verify('', '1.2.3.4'));
    }

    // -----------------------------------------------------------------
    // turnstile_expected_hostname / turnstile_check_result (pure)
    // -----------------------------------------------------------------

    public function testExpectedHostnameFromSiteUrl(): void
    {
        $this->_install_fixture(['site_url' => 'https://Levels.WKCC.org/']);
        $this->assertSame('levels.wkcc.org', turnstile_expected_hostname());

        $this->_install_fixture([]);
        $this->assertSame('', turnstile_expected_hostname());
    }

    public function testCheckResultAcceptsMatchingHostname(): void
    {
        $this->assertTrue(turnstile_check_result(
            ['success' => true, 'hostname' => 'levels.wkcc.org'], 'levels.wkcc.org'
        ));
        // Case-insensitive.
        $this->assertTrue(turnstile_check_result(
            ['success' => true, 'hostname' => 'LEVELS.wkcc.org'], 'levels.wkcc.org'
        ));
    }

    public function testCheckResultRejectsHostnameMismatch(): void
    {
        // Token solved on another site that embeds our public site key.
        $this->assertFalse(turnstile_check_result(
            ['success' => true, 'hostname' => 'evil.example'], 'levels.wkcc.org'
        ));
        $this->assertFalse(turnstile_check_result(
            ['success' => true], 'levels.wkcc.org'
        ));
        $this->assertFalse(turnstile_check_result(
            ['success' => true, 'hostname' => ['levels.wkcc.org']], 'levels.wkcc.org'
        ));
    }

    public function testCheckResultRejectsFailure(): void
    {
        $this->assertFalse(turnstile_check_result(
            ['success' => false, 'hostname' => 'levels.wkcc.org', 'error-codes' => ['invalid-input-response']],
            'levels.wkcc.org'
        ));
        $this->assertFalse(turnstile_check_result([], 'levels.wkcc.org'));
    }

    public function testCheckResultSkipsHostnameWhenUnknown(): void
    {
        $this->assertTrue(turnstile_check_result(['success' => true], ''));
    }

    public function testVerifyReturnsFalseOnEmptyResponseWhenEnabled(): void
    {
        // Enabled + empty client token → fail fast, no HTTP call attempted.
        $this->_install_fixture([
            'turnstile_site_key' => 's', 'turnstile_secret' => 'k',
        ]);
        $this->assertFalse(turnstile_verify('', '1.2.3.4'));
    }
}
