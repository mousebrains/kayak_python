<?php

declare(strict_types=1);

/**
 * The two database layouts the PHP suites run in. CI runs the suite once in
 * each: single (one kayak.db, as without EDITOR_DATABASE_URL) and split
 * (KAYAK_TEST_DB_LAYOUT=split), where the editor tables live in their own
 * editor.db (separation C, docs/PLAN_db_split_web_readonly.md).
 *
 * In the split layout the functional harness injects a read-write connection
 * with editor.db attached, so every handler runs against editor tables in
 * another file. The integration harness serves PHP's real split-mode connection
 * (`kayak_open_db`: the published snapshot read-only, editor.db attached), and
 * DbSplitTest checks that connection's guarantees directly.
 */
final class TestDbLayout
{
    public static function split(): bool
    {
        return getenv('KAYAK_TEST_DB_LAYOUT') === 'split';
    }

    /** The editor DB beside $riverPath in the split layout, else ''. */
    public static function editorPath(string $riverPath): string
    {
        return self::split() ? self::sibling($riverPath, 'editor') : '';
    }

    /** The web snapshot beside $riverPath in the split layout, else ''. */
    public static function snapshotPath(string $riverPath): string
    {
        return self::split() ? self::sibling($riverPath, 'web') : '';
    }

    /** Environment assignments for a `levels` command against this layout. */
    public static function levelsEnv(string $riverPath): string
    {
        $env = 'DATABASE_URL=' . escapeshellarg('sqlite:///' . $riverPath);
        $editor = self::editorPath($riverPath);
        if ($editor !== '') {
            $env .= ' EDITOR_DATABASE_URL=' . escapeshellarg('sqlite:///' . $editor);
        }
        return $env;
    }

    /** A read-write connection for seeding and assertions (editor.db attached when split). */
    public static function open(string $riverPath): PDO
    {
        $pdo = new PDO('sqlite:' . $riverPath);
        $pdo->setAttribute(PDO::ATTR_ERRMODE, PDO::ERRMODE_EXCEPTION);
        $pdo->setAttribute(PDO::ATTR_DEFAULT_FETCH_MODE, PDO::FETCH_ASSOC);
        $pdo->exec('PRAGMA foreign_keys=ON');
        $editor = self::editorPath($riverPath);
        if ($editor !== '') {
            $pdo->prepare('ATTACH DATABASE ? AS ed')->execute([$editor]);
        }
        return $pdo;
    }

    /** Remove the files a layout created next to $riverPath (not $riverPath itself). */
    public static function cleanup(string $riverPath): void
    {
        foreach ([self::editorPath($riverPath), self::snapshotPath($riverPath)] as $path) {
            foreach (['', '-wal', '-shm', '-journal'] as $suffix) {
                if ($path !== '' && file_exists($path . $suffix)) {
                    unlink($path . $suffix);
                }
            }
        }
    }

    private static function sibling(string $riverPath, string $name): string
    {
        return (string) preg_replace('/\.db$/', '', $riverPath) . "-$name.db";
    }
}
