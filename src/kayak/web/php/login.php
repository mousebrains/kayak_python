<?php
declare(strict_types=1);
/**
 * Editor login — email + magic-link flow.
 *
 * GET  /login.php[?next=/path]            Show email form
 * POST /login.php                         Issue and send magic link
 *
 * Feature-flagged behind EDITOR_FEATURE. When off, returns 404.
 */
require_once __DIR__ . '/includes/db.php';
require_once __DIR__ . '/includes/auth.php';
require_once __DIR__ . '/includes/mail.php';
require_once __DIR__ . '/includes/mail_quota.php';
require_once __DIR__ . '/includes/turnstile.php';
require_once __DIR__ . '/includes/header.php';
require_once __DIR__ . '/includes/footer.php';

require_editor_feature();

$next = safe_next_url($_GET['next'] ?? $_POST['next'] ?? null);

// Already signed in? If an explicit ?next was supplied (e.g. the Comment
// link bouncing through login), honor it. Otherwise land on /account.php
// so the visitor sees that they're signed in rather than silently hitting
// the same page they came from.
$ed_current = current_editor();
if ($ed_current !== null) {
    header('Location: ' . (isset($_GET['next']) ? $next : '/account.php'));
    exit;
}

$error = '';
$info  = '';

if ($_SERVER['REQUEST_METHOD'] === 'POST') {
    require_csrf();

    $email = normalize_email((string)($_POST['email'] ?? ''));
    if (filter_var($email, FILTER_VALIDATE_EMAIL) === false) {
        $error = 'Please enter a valid email address.';
    } elseif (!turnstile_verify((string)($_POST['cf-turnstile-response'] ?? ''),
                                (string)($_SERVER['REMOTE_ADDR'] ?? ''))) {
        $error = 'Captcha verification failed. Please try again.';
    } else {
        try {
            $issued = issue_magic_link($email, $next);
            // Global outbound-mail cap, checked only for a send that will
            // really happen (after the per-email/per-IP throttle and ban
            // checks inside issue_magic_link). Over the cap the link is
            // silently not sent: same response, so no enumeration signal.
            if (!$issued['banned']
                && mail_quota_take(get_db(), 'login', is_string($_SERVER['REMOTE_ADDR'] ?? null) ? $_SERVER['REMOTE_ADDR'] : '')) {
                $tok  = $issued['token'];
                $base = mail_site_url();
                $link = $base . '/auth.php?t=' . urlencode($tok)
                      . '&next=' . rawurlencode($next);
                $body = render_magic_link_email(
                    $link,
                    (string)($_SERVER['REMOTE_ADDR'] ?? ''),
                    $_SERVER['HTTP_USER_AGENT'] ?? null
                );
                send_email($email, 'Sign in to ' . mail_site_name(), $body);
            }
            // Same response whether the email existed, was new, or is banned.
            $info = 'If that email can sign in, a login link is on its way. '
                  . 'The link expires in 30 minutes.';
        } catch (Throwable $e) {
            error_log('login.php: ' . $e->getMessage());
            $error = 'Something went wrong sending the email. Please try again.';
        }
    }
}

$csrf = htmlspecialchars(csrf_token());
$next_attr = htmlspecialchars($next);

header('Cache-Control: no-store');
include_header('Sign in', '', 'Sign in to ' . mail_site_name() . '.', turnstile_script_tag());
?>
<h2>Sign in</h2>

<?php if ($info !== ''): ?>
<p style="padding:.6rem;background:#e8f4ea;border:1px solid #b7dcc0;border-radius:4px"><?= htmlspecialchars($info) ?></p>
<?php endif ?>

<?php if ($error !== ''): ?>
<p style="padding:.6rem;background:#fde8e8;border:1px solid #f5b5b5;border-radius:4px"><?= htmlspecialchars($error) ?></p>
<?php endif ?>

<?php if ($info === ''): ?>
<form method="POST" action="/login.php" class="edit-form" style="max-width:420px">
  <input type="hidden" name="csrf_token" value="<?= $csrf ?>">
  <input type="hidden" name="next" value="<?= $next_attr ?>">
  <label for="email">Email address</label>
  <input type="email" id="email" name="email" required autocomplete="email"
         value="<?= htmlspecialchars((string)($_POST['email'] ?? '')) ?>">
  <?= turnstile_widget() ?>
  <button type="submit" style="margin-top:.75rem">Email me a login link</button>
</form>

<p style="margin-top:1.5rem;font-size:.85rem;color:var(--c-text-muted)">
  We will email you a one-time link that signs you in for seven days. No
  password is required. New addresses are created as a <em>pending</em>
  account; the maintainer decides when to widen access.
</p>
<?php endif ?>

<?php include_footer(); ?>
