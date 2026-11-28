<?php

declare(strict_types=1);

require_once __DIR__ . '/../../src/kayak/web/php/includes/csp_report.php';

use PHPUnit\Framework\TestCase;

/**
 * csp_report_lines() / csp_report_append() — bounds on the anonymous
 * CSP sink (hardening review 2026-11-27: a 16 KB `[[],[],…]` body with a
 * 3 KB User-Agent used to append ~17 MB per request).
 */
final class CspReportTest extends TestCase
{
    /** @var list<string> */
    private array $tmpFiles = [];

    protected function tearDown(): void
    {
        foreach ($this->tmpFiles as $f) {
            @unlink($f);
        }
        $this->tmpFiles = [];
    }

    private function tmp(): string
    {
        $f = tempnam(sys_get_temp_dir(), 'kayak-csp-test-');
        $this->assertNotFalse($f);
        $this->tmpFiles[] = $f;
        return $f;
    }

    /** @return array<string, mixed> */
    private static function decode(string $line): array
    {
        $d = json_decode($line, true);
        self::assertIsArray($d);
        return $d;
    }

    private const TS = '2026-11-27T12:00:00-08:00';

    public function testLevel1ReportParsed(): void
    {
        $body = json_encode(['csp-report' => [
            'document-uri'       => 'https://levels.wkcc.org/',
            'violated-directive' => 'script-src',
            'blocked-uri'        => 'https://evil.example/x.js',
            'line-number'        => 12,
        ]]);
        $this->assertIsString($body);
        $lines = csp_report_lines($body, '1.2.3.4', 'UA', self::TS);
        $this->assertCount(1, $lines);
        $d = self::decode($lines[0]);
        $this->assertSame(self::TS, $d['ts']);
        $this->assertSame('1.2.3.4', $d['ip']);
        $this->assertSame('script-src', $d['violated']);
        $this->assertSame('https://evil.example/x.js', $d['blocked']);
        $this->assertSame(12, $d['line']);
    }

    public function testReportingApiV2Parsed(): void
    {
        $body = json_encode([[
            'type' => 'csp-violation',
            'body' => ['documentURL' => 'https://levels.wkcc.org/', 'effectiveDirective' => 'img-src',
                'blockedURL' => 'https://x.example/a.png', 'lineNumber' => 3],
        ]]);
        $this->assertIsString($body);
        $lines = csp_report_lines($body, 'ip', 'ua', self::TS);
        $this->assertCount(1, $lines);
        $d = self::decode($lines[0]);
        $this->assertSame('img-src', $d['violated']);
        $this->assertSame('https://x.example/a.png', $d['blocked']);
    }

    public function testAmplificationPayloadProducesNothing(): void
    {
        // The original attack: ~5,400 empty elements in a 16 KB body.
        $body = '[' . implode(',', array_fill(0, 5400, '[]')) . ']';
        $this->assertSame([], csp_report_lines($body, 'ip', str_repeat('A', 3000), self::TS));
    }

    public function testReportsPerRequestCapped(): void
    {
        $one  = ['type' => 'csp-violation', 'body' => ['effectiveDirective' => 'script-src']];
        $body = json_encode(array_fill(0, 500, $one));
        $this->assertIsString($body);
        $lines = csp_report_lines($body, 'ip', 'ua', self::TS);
        $this->assertCount(CSP_REPORT_MAX_REPORTS, $lines);
    }

    public function testWorstCaseBytesPerRequestBounded(): void
    {
        // Every field at maximum size, many reports, huge UA: the output
        // must stay within a small fixed bound (~MAX_REPORTS * fields * MAX_FIELD).
        $big = str_repeat('x', 10000);
        $one = ['type' => 'csp-violation', 'body' => [
            'documentURL' => $big, 'referrer' => $big, 'effectiveDirective' => $big,
            'effective-directive' => $big, 'blockedURL' => $big, 'sourceFile' => $big,
        ]];
        $body = json_encode(array_fill(0, 50, $one));
        $this->assertIsString($body);
        $lines = csp_report_lines($body, str_repeat('9', 1000), $big, self::TS);
        $total = strlen(implode("\n", $lines));
        $this->assertLessThanOrEqual(CSP_REPORT_MAX_REPORTS * (9 * CSP_REPORT_MAX_FIELD + 300), $total);
        $d = self::decode($lines[0]);
        $this->assertSame(CSP_REPORT_MAX_FIELD, strlen((string)$d['ua']));
        $this->assertSame(CSP_REPORT_MAX_FIELD, strlen((string)$d['ip']));
    }

    public function testNestedValuesBecomeNull(): void
    {
        $body = json_encode(['csp-report' => [
            'violated-directive' => 'script-src',
            'document-uri'       => ['nested' => str_repeat('y', 10000)],
            'line-number'        => [1, 2, 3],
        ]]);
        $this->assertIsString($body);
        $lines = csp_report_lines($body, 'ip', 'ua', self::TS);
        $d = self::decode($lines[0]);
        $this->assertNull($d['document_uri']);
        $this->assertNull($d['line']);
    }

    public function testTruncationSplittingUtf8StillEncodes(): void
    {
        // 255 ASCII bytes + a 3-byte char: the cut at 256 splits it.
        $body = json_encode(['csp-report' => [
            'violated-directive' => 'script-src',
            'blocked-uri'        => str_repeat('a', 255) . '€',
        ]]);
        $this->assertIsString($body);
        $lines = csp_report_lines($body, 'ip', 'ua', self::TS);
        $this->assertCount(1, $lines);
    }

    public function testExtensionAndEvalReportsDropped(): void
    {
        foreach (['chrome-extension', 'moz-extension://abc/x.js', 'sandbox eval code'] as $src) {
            $body = json_encode(['csp-report' => ['violated-directive' => 'script-src', 'source-file' => $src]]);
            $this->assertIsString($body);
            $this->assertSame([], csp_report_lines($body, 'ip', 'ua', self::TS), $src);
        }
    }

    public function testJunkBodiesProduceNothing(): void
    {
        foreach (['', 'not json', '42', '"str"', '{}', '{"csp-report": "x"}', '[1,2,3]'] as $body) {
            $this->assertSame([], csp_report_lines($body, 'ip', 'ua', self::TS), $body);
        }
    }

    public function testAppendWritesAndRespectsCap(): void
    {
        $f = $this->tmp();
        $this->assertTrue(csp_report_append($f, ['{"a":1}'], 100));
        $this->assertSame("{\"a\":1}\n", file_get_contents($f));

        file_put_contents($f, str_repeat('z', 100));
        $this->assertFalse(csp_report_append($f, ['{"a":1}'], 100));
        $this->assertSame(100, filesize($f));
    }

    public function testAppendNoopOnEmptyAndCreatesMissingFile(): void
    {
        $f = $this->tmp();
        unlink($f);
        $this->assertFalse(csp_report_append($f, [], 100));
        $this->assertFileDoesNotExist($f);
        $this->assertTrue(csp_report_append($f, ['x'], 100));
        $this->assertFileExists($f);
    }
}
