<?php

declare(strict_types=1);

use PHPUnit\Framework\TestCase;

/**
 * Guards PHP's split-mode connection (`kayak_open_db` in includes/db.php):
 * the river snapshot read-only as `main`, editor.db attached read-write as `ed`
 * (separation C, docs/PLAN_db_split_web_readonly.md). Runs in both layouts; it
 * builds its own files rather than using the suite's.
 *
 * The snapshot is made 0440, as the host makes it read-only to kayak-web, since
 * that is what keeps river tables unwritable. testOpensUnderOpenBasedir runs
 * the connection in a `php -d open_basedir=...` subprocess, as PHP-FPM does in
 * production: the first split release opened `file:` URIs, which pdo_sqlite
 * refuses under open_basedir, and every test passed without it.
 */
final class DbSplitTest extends TestCase
{
    private string $dir = '';

    public static function setUpBeforeClass(): void
    {
        require_once __DIR__ . '/../../src/kayak/web/php/includes/db.php';
    }

    protected function setUp(): void
    {
        if (function_exists('posix_geteuid') && posix_geteuid() === 0) {
            $this->markTestSkipped('root can write a 0440 file, so the read-only snapshot cannot be modelled');
        }
        $this->dir = sys_get_temp_dir() . '/kayak-dbsplit-' . bin2hex(random_bytes(6));
        mkdir($this->dir, 0700);
        $river = new PDO('sqlite:' . $this->river());
        $river->exec("CREATE TABLE reach (id INTEGER PRIMARY KEY, name TEXT); INSERT INTO reach VALUES (1, 'McKenzie')");
        $river = null;
        $editor = new PDO('sqlite:' . $this->editor());
        $editor->exec('CREATE TABLE editor (id INTEGER PRIMARY KEY, email TEXT, reach_id INTEGER)');
        $editor = null;
        chmod($this->river(), 0440);
    }

    protected function tearDown(): void
    {
        if ($this->dir === '') {
            return;
        }
        foreach (glob($this->dir . '/*') ?: [] as $file) {
            unlink($file);
        }
        rmdir($this->dir);
        Config::install_for_tests([]);  // as bootstrap.php leaves it
    }

    private function river(): string
    {
        return $this->dir . '/web.db';
    }

    private function editor(): string
    {
        return $this->dir . '/editor.db';
    }

    public function testReadsTheSnapshotAndWritesEditorRowsThroughOneConnection(): void
    {
        $db = kayak_open_db($this->river(), $this->editor());
        $this->assertSame('McKenzie', $db->query('SELECT name FROM reach')->fetchColumn());
        $db->exec('BEGIN IMMEDIATE');
        $db->exec("INSERT INTO editor (email, reach_id) VALUES ('a@example.invalid', 1)");
        $db->exec('COMMIT');
        $joined = $db->query(
            "SELECT e.email || ' -> ' || r.name FROM editor e JOIN reach r ON r.id = e.reach_id"
        )->fetchColumn();
        $this->assertSame('a@example.invalid -> McKenzie', $joined);
    }

    public function testAWriteToARiverTableIsRefused(): void
    {
        $before = sha1_file($this->river());
        $db = kayak_open_db($this->river(), $this->editor());
        try {
            $db->exec("INSERT INTO reach (name) VALUES ('nope')");
            $this->fail('a river write must fail in split mode');
        } catch (PDOException $e) {
            $this->assertStringContainsString('readonly database', $e->getMessage());
        }
        $db = null;
        $this->assertSame($before, sha1_file($this->river()));
    }

    public function testEditorDbRunsInWalAndTheSnapshotGetsNoSideFiles(): void
    {
        $db = kayak_open_db($this->river(), $this->editor());
        $this->assertSame('wal', $db->query('PRAGMA ed.journal_mode')->fetchColumn());
        $this->assertSame('McKenzie', $db->query('SELECT name FROM reach')->fetchColumn());
        foreach (['-wal', '-shm', '-journal'] as $suffix) {
            $this->assertFileDoesNotExist($this->river() . $suffix);
        }
    }

    public function testAMissingEditorDbIsRefusedNotCreated(): void
    {
        unlink($this->editor());
        try {
            kayak_open_db($this->river(), $this->editor());
            $this->fail('attaching a missing editor.db must fail');
        } catch (PDOException $e) {
            $this->assertStringContainsString('unable to open', $e->getMessage());
        }
        $this->assertFileDoesNotExist($this->editor());
    }

    public function testAnUnwritableEditorDbFailsClosed(): void
    {
        // SQLite would attach it read-only: pages load, every editor write fails.
        chmod($this->editor(), 0440);
        $this->expectException(RuntimeException::class);
        $this->expectExceptionMessage('editor database');
        kayak_open_db($this->river(), $this->editor());
    }

    public function testAMissingSnapshotIsRefusedNotCreated(): void
    {
        unlink($this->river());
        try {
            kayak_open_db($this->river(), $this->editor());
            $this->fail('opening a missing snapshot must fail');
        } catch (PDOException $e) {
            $this->assertStringContainsString('unable to open', $e->getMessage());
        }
        $this->assertFileDoesNotExist($this->river());
    }

    public function testAWritableSnapshotFailsClosed(): void
    {
        chmod($this->river(), 0640);
        $this->expectException(RuntimeException::class);
        $this->expectExceptionMessage('writable by this process');
        kayak_open_db($this->river(), $this->editor());
    }

    public function testOpensUnderOpenBasedir(): void
    {
        $includes = realpath(__DIR__ . '/../../src/kayak/web/php/includes');
        $this->assertIsString($includes);
        $script = $this->dir . '/probe.php';
        file_put_contents($script, <<<'PHP'
            <?php
            declare(strict_types=1);
            require $argv[1] . '/db.php';
            $db = kayak_open_db($argv[2], $argv[3]);
            $db->exec('BEGIN IMMEDIATE');
            $db->exec("INSERT INTO editor (email, reach_id) VALUES ('b@example.invalid', 1)");
            $db->exec('COMMIT');
            echo $db->query('SELECT e.email || ":" || r.name FROM editor e JOIN reach r ON r.id = e.reach_id')
                ->fetchColumn(), "\n";
            try {
                $db->exec("UPDATE reach SET name = 'x'");
                echo "river write allowed\n";
            } catch (PDOException $e) {
                echo "river write refused\n";
            }
            PHP);
        // -d overrides any open_basedir php.ini sets; the rest of the ini (and
        // so the extensions) stays as this PHP is configured.
        $cmd = [
            PHP_BINARY,
            '-d', 'open_basedir=' . $this->dir . ':' . $includes,
            '-d', 'display_errors=stderr',
            $script, $includes, $this->river(), $this->editor(),
        ];
        $proc = proc_open($cmd, [1 => ['pipe', 'w'], 2 => ['pipe', 'w']], $pipes);
        $this->assertIsResource($proc);
        $out = (string) stream_get_contents($pipes[1]);
        $err = (string) stream_get_contents($pipes[2]);
        fclose($pipes[1]);
        fclose($pipes[2]);
        $rc = proc_close($proc);
        $this->assertSame(0, $rc, "probe failed under open_basedir: $err");
        $this->assertSame("b@example.invalid:McKenzie\nriver write refused\n", $out, $err);
    }

    public function testOneDatabaseWhenNoEditorPathIsGiven(): void
    {
        chmod($this->river(), 0640);  // one database: kayak.db, which PHP writes
        $db = kayak_open_db($this->river(), null);
        $this->assertSame('wal', $db->query('PRAGMA journal_mode')->fetchColumn());
        $db->exec("INSERT INTO reach (name) VALUES ('Santiam')");
        $this->assertSame(2, (int) $db->query('SELECT count(*) FROM reach')->fetchColumn());
    }

    public function testConfigPicksTheLayout(): void
    {
        Config::install_for_tests(['database_path' => '/db/kayak.db']);
        $this->assertSame(['/db/kayak.db', null], _db_paths());
        Config::install_for_tests([
            'database_path' => '/db/kayak.db',
            'editor_database_path' => '/db-web/editor.db',
            'web_db_path' => '/cache/web.db',
        ]);
        $this->assertSame(['/cache/web.db', '/db-web/editor.db'], _db_paths());
    }

    public function testSplitModeWithoutASnapshotPathFailsClosed(): void
    {
        Config::install_for_tests(['editor_database_path' => '/db-web/editor.db']);
        $this->expectException(RuntimeException::class);
        _db_paths();
    }
}
