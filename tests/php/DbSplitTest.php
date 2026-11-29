<?php

declare(strict_types=1);

use PHPUnit\Framework\TestCase;

/**
 * Guards PHP's split-mode connection (`kayak_open_db` in includes/db.php):
 * the river snapshot read-only as `main`, editor.db attached read-write as `ed`
 * (separation C, docs/PLAN_db_split_web_readonly.md). Runs in both layouts; it
 * builds its own files rather than using the suite's.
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
        $this->dir = sys_get_temp_dir() . '/kayak-dbsplit-' . bin2hex(random_bytes(6));
        mkdir($this->dir, 0700);
        $river = new PDO('sqlite:' . $this->river());
        $river->exec("CREATE TABLE reach (id INTEGER PRIMARY KEY, name TEXT); INSERT INTO reach VALUES (1, 'McKenzie')");
        $river = null;
        $editor = new PDO('sqlite:' . $this->editor());
        $editor->exec('CREATE TABLE editor (id INTEGER PRIMARY KEY, email TEXT, reach_id INTEGER)');
        $editor = null;
    }

    protected function tearDown(): void
    {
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

    public function testOneDatabaseWhenNoEditorPathIsGiven(): void
    {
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
