<?php

declare(strict_types=1);

require_once __DIR__ . '/FunctionalTestCase.php';
require_once __DIR__ . '/../../src/kayak/web/php/includes/mail_quota.php';
require_once __DIR__ . '/../../src/kayak/web/php/includes/mail.php';

/**
 * Global outbound-mail caps (includes/mail_quota.php, migration 0080) and
 * the fixed-vocabulary browser label used in the magic-link email
 * (hardening review 2026-11-27).
 */
final class MailQuotaTest extends FunctionalTestCase
{
    protected function setUp(): void
    {
        parent::setUp();
        $this->pdo()->exec('DELETE FROM mail_send_log');
    }

    private function rowsFor(string $kind): int
    {
        $stmt = $this->pdo()->prepare('SELECT COUNT(*) FROM mail_send_log WHERE kind = ?');
        $stmt->execute([$kind]);
        return (int)$stmt->fetchColumn();
    }

    /** Insert $n rows for $kind, $age_sql ago (SQLite modifier, e.g. '-30 minutes'). */
    private function seed(string $kind, int $n, string $age_sql, ?string $ip = null): void
    {
        $stmt = $this->pdo()->prepare(
            "INSERT INTO mail_send_log (kind, ip, created_at) VALUES (?, ?, datetime('now', ?))"
        );
        for ($i = 0; $i < $n; $i++) {
            $stmt->execute([$kind, $ip, $age_sql]);
        }
    }

    public function testTakeRecordsSend(): void
    {
        $this->assertTrue(mail_quota_take($this->pdo(), 'login', '203.0.113.7'));
        $this->assertSame(1, $this->rowsFor('login'));
        $this->assertFalse($this->pdo()->inTransaction());
    }

    public function testHourlyCapRefuses(): void
    {
        [$hour] = mail_quota_caps('login');
        $this->seed('login', $hour, '-10 minutes');
        $this->assertFalse(mail_quota_take($this->pdo(), 'login', '203.0.113.7'));
        $this->assertSame($hour, $this->rowsFor('login'), 'refused send must not be recorded');
    }

    public function testHourlyWindowSlides(): void
    {
        [$hour] = mail_quota_caps('login');
        $this->seed('login', $hour, '-61 minutes');
        $this->assertTrue(mail_quota_take($this->pdo(), 'login', '203.0.113.7'));
    }

    public function testDailyCapRefuses(): void
    {
        [, $day] = mail_quota_caps('login');
        $this->seed('login', $day, '-3 hours');
        $this->assertFalse(mail_quota_take($this->pdo(), 'login', '203.0.113.7'));
    }

    public function testKindsAreIndependent(): void
    {
        [$hour] = mail_quota_caps('login');
        $this->seed('login', $hour, '-1 minutes');
        $this->assertTrue(mail_quota_take($this->pdo(), 'contact', '203.0.113.7'));
    }

    public function testContactPerIpDailyCap(): void
    {
        [, , $ip_day] = mail_quota_caps('contact');
        $this->assertGreaterThan(0, $ip_day);
        $this->seed('contact', $ip_day, '-5 hours', '198.51.100.1');
        $this->assertFalse(mail_quota_take($this->pdo(), 'contact', '198.51.100.1'));
        // A different IP still gets through.
        $this->assertTrue(mail_quota_take($this->pdo(), 'contact', '198.51.100.2'));
    }

    public function testLoginHasNoPerIpCapHere(): void
    {
        // login's per-IP limit lives in magic_link_under_throttle().
        $this->seed('login', 5, '-5 hours', '198.51.100.1');
        $this->assertTrue(mail_quota_take($this->pdo(), 'login', '198.51.100.1'));
    }

    public function testUnknownKindThrows(): void
    {
        $this->expectException(InvalidArgumentException::class);
        mail_quota_take($this->pdo(), 'bogus', '');
    }

    public function testEmptyIpStoredAsNull(): void
    {
        $this->assertTrue(mail_quota_take($this->pdo(), 'contact', ''));
        $ip = $this->pdo()->query('SELECT ip FROM mail_send_log')->fetchColumn();
        $this->assertNull($ip);
    }

    // ---- mail_browser_label --------------------------------------------

    public function testBrowserLabelCommonAgents(): void
    {
        $cases = [
            'Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:126.0) Gecko/20100101 Firefox/126.0' => 'Firefox on Windows',
            'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.5 Safari/605.1.15' => 'Safari on macOS',
            'Mozilla/5.0 (iPhone; CPU iPhone OS 17_5 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.5 Mobile/15E148 Safari/604.1' => 'Safari on iOS',
            'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36' => 'Chrome on Windows',
            'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36 Edg/126.0.0.0' => 'Edge on Windows',
            'Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Mobile Safari/537.36' => 'Chrome on Android',
            'curl/8.14.1' => 'Unknown browser',
        ];
        foreach ($cases as $ua => $want) {
            $this->assertSame($want, mail_browser_label($ua), $ua);
        }
        $this->assertSame('Unknown browser', mail_browser_label(null));
        $this->assertSame('Unknown browser', mail_browser_label(''));
    }

    public function testBrowserLabelNeverEchoesAttackerText(): void
    {
        $ua = 'Firefox/1 Windows YOUR ACCOUNT IS LOCKED, verify at http://phish.example now';
        $label = mail_browser_label($ua);
        $this->assertSame('Firefox on Windows', $label);
        $body = render_magic_link_email('https://levels.wkcc.org/auth.php?t=x', '203.0.113.7', $ua);
        $this->assertStringNotContainsString('phish', $body);
        $this->assertStringNotContainsString('LOCKED', $body);
    }
}
