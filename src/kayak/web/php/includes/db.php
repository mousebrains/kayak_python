<?php
declare(strict_types=1);
/**
 * SQLite database connection helper.
 *
 * Resolves the database path via the typed config (`Config::str('database_path')`,
 * sourced from /etc/kayak/runtime-config.json), falling back to the SQLITE_PATH
 * env var, then — last resort — to a path relative to where db.php is *deployed*.
 * At runtime db.php lives at <docroot>/includes/db.php (`levels build` copies the
 * PHP layer into OUTPUT_DIR), so dirname(__DIR__, 2) is the deploy root's parent
 * and `/DB/kayak.db` is the sibling-of-deploy-root convention shared with
 * backup/decimate — e.g. prod /home/pat/public_html/includes/db.php ->
 * /home/pat/DB/kayak.db. (The PHP source ships in the package at
 * src/kayak/web/php/includes after S4a-2 slice B2, but this last-resort path is
 * only meaningful for the deployed copy; dev/prod always set database_path or
 * SQLITE_PATH.)
 */

require_once __DIR__ . '/config.php';
require_once __DIR__ . '/http_exit.php';

/**
 * Resolve the SQLite path without opening a connection, so it's unit-testable.
 */
function _sqlite_path(): string {
    $cfg = Config::str('database_path');
    if ($cfg !== '') return $cfg;
    $env = getenv('SQLITE_PATH');
    if ($env !== false && $env !== '') return $env;
    return dirname(__DIR__, 2) . '/DB/kayak.db';
}

/**
 * Which files to open: `[river, editor]`, with `editor` null for one database.
 *
 * Split mode (separation C, docs/PLAN_db_split_web_readonly.md) starts when the
 * runtime config names `editor_database_path`. River data then comes from the
 * read-only snapshot at `web_db_path` (published by `levels publish-web-db`),
 * and the editor tables from editor.db. emit-config refuses split mode without a
 * snapshot path; failing closed here covers a hand-written config.
 *
 * @return array{0: string, 1: string|null}
 */
function _db_paths(): array {
    $editor = Config::str('editor_database_path');
    if ($editor === '') {
        return [_sqlite_path(), null];
    }
    $river = Config::str('web_db_path');
    if ($river === '') {
        throw new RuntimeException('editor_database_path is set but web_db_path is not');
    }
    return [$river, $editor];
}

/**
 * Open the database: one file (editor null), or split mode.
 *
 * In split mode, `main` is the river snapshot and editor.db is attached
 * read-write as `ed`. Unqualified table names resolve to whichever database
 * holds the table, so queries are the same in both layouts.
 *
 * Both files are opened by plain path, never as `file:` URIs: under PHP-FPM's
 * open_basedir, pdo_sqlite refuses every URI filename outright, and refuses an
 * ATTACH whose filename is a bound parameter (it can't check a name it doesn't
 * have yet), so the ATTACH path is a quoted literal. That rules out marking
 * `main` read-only through `?mode=ro` (and opening the connection READONLY
 * would make `ed` read-only too). The snapshot is read-only to PHP on disk
 * instead: the host grants kayak-web only read on web.db and its directory,
 * and SQLite opens a file it can't write read-only, so a write to a river table
 * fails ("attempt to write a readonly database"). Split mode therefore refuses
 * to start when the snapshot is writable by this process: a wrong grant is a
 * 503, never silently writable river data. The connection is opened without
 * SQLITE_OPEN_CREATE, so a missing snapshot or editor.db is an error, not a new
 * empty file. The snapshot is in rollback-journal mode and only ever replaced
 * by a rename, so reading it creates no side files; a request that is open
 * across a publish keeps reading the old inode.
 *
 * Found in production on 2026-11-28: the URI version passed every test, none of
 * which ran with open_basedir, and failed on the first request.
 */
function kayak_open_db(string $river, ?string $editor): PDO {
    $options = [
        PDO::ATTR_ERRMODE => PDO::ERRMODE_EXCEPTION,
        PDO::ATTR_DEFAULT_FETCH_MODE => PDO::FETCH_ASSOC,
        // SQLite PDO uses native prepares regardless, but pinning this off
        // defends against a future driver swap (e.g. MySQL/Postgres) where
        // emulated prepares are on by default and silently lose type info.
        PDO::ATTR_EMULATE_PREPARES => false,
    ];
    if ($editor === null) {
        $pdo = new PDO("sqlite:$river", null, null, $options);
        $pdo->exec('PRAGMA journal_mode=WAL');
        $pdo->exec('PRAGMA foreign_keys=ON');
        $pdo->exec('PRAGMA busy_timeout=30000');
        $pdo->exec('PRAGMA synchronous=NORMAL');
        return $pdo;
    }
    if (is_writable($river)) {
        throw new RuntimeException(
            "split mode: the web snapshot $river is writable by this process; "
            . 'it must be read-only to PHP (docs/operations.md, host preparation)'
        );
    }
    // The same fallback would attach an unwritable editor.db read-only: reads
    // work, and every editor write fails. Refuse that as loudly as the above.
    if (file_exists($editor) && !is_writable($editor)) {
        throw new RuntimeException(
            "split mode: the editor database $editor is not writable by this process "
            . '(docs/operations.md, host preparation)'
        );
    }
    // READWRITE without CREATE: SQLite falls back to read-only for a file it
    // can't write (the snapshot) and refuses to create a missing one.
    $options[Pdo\Sqlite::ATTR_OPEN_FLAGS] = Pdo\Sqlite::OPEN_READWRITE;
    $pdo = new PDO('sqlite:' . $river, null, null, $options);
    $pdo->exec('ATTACH DATABASE ' . $pdo->quote($editor) . ' AS ed');
    $pdo->exec('PRAGMA ed.journal_mode=WAL');
    $pdo->exec('PRAGMA foreign_keys=ON');
    $pdo->exec('PRAGMA busy_timeout=30000');
    $pdo->exec('PRAGMA ed.synchronous=NORMAL');
    return $pdo;
}

function get_db(): PDO {
    // Test seam: functional tests inject a seeded PDO via $GLOBALS so the
    // handler-under-test and the shared chrome (current_editor, …) share one
    // in-memory DB. Never set in production.
    /** @var PDO|null $override */
    $override = $GLOBALS['__kayak_test_db'] ?? null;
    if ($override instanceof PDO) {
        return $override;
    }

    static $pdo = null;
    if ($pdo !== null) return $pdo;

    try {
        [$river, $editor] = _db_paths();
        $pdo = kayak_open_db($river, $editor);
    } catch (\PDOException | \RuntimeException $e) {
        error_log('Database connection failed: ' . $e->getMessage());
        http_response_code(503);
        exit('Service temporarily unavailable');
    }
    return $pdo;
}

/**
 * Run a query and return its statement, narrowing PDO::query()'s
 * `PDOStatement|false` return. PDO runs in ERRMODE_EXCEPTION (see get_db), so a
 * failed query throws rather than returning false — the assert records that
 * invariant for static analysis and never fires at runtime.
 */
function db_query(PDO $db, string $sql): PDOStatement {
    $stmt = $db->query($sql);
    assert($stmt !== false);
    return $stmt;
}

/**
 * fetchAll() typed as the list<array<string, mixed>> our FETCH_ASSOC default
 * actually yields — PHPStan's PDOStatement::fetchAll() stub returns a bare
 * `array`, dropping the row shape.
 *
 * @return list<array<string, mixed>>
 */
function db_rows(PDOStatement $stmt): array {
    /** @var list<array<string, mixed>> */
    return $stmt->fetchAll();
}

/**
 * fetch() typed as the single row (or false) our FETCH_ASSOC default yields —
 * PHPStan's PDOStatement::fetch() stub returns a bare `mixed`.
 *
 * @return array<string, mixed>|false
 */
function db_row(PDOStatement $stmt): array|false {
    /** @var array<string, mixed>|false */
    return $stmt->fetch();
}

/**
 * Fetch a reach by ID, or exit 404 if not found.
 *
 * @return array<string, mixed> The reach row.
 */
function get_reach_or_404(int $id): array {
    $stmt = get_db()->prepare('SELECT * FROM reach WHERE id = ?');
    $stmt->execute([$id]);
    $reach = $stmt->fetch();
    if ($reach === false) {
        require_once __DIR__ . '/error.php';
        render_error_page(
            404,
            'Reach not found',
            '<p>No reach with id ' . $id . ' exists. It may have been removed or merged.</p>'
        );
    }
    return $reach;
}
