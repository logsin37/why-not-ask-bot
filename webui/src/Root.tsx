import { useLayoutEffect } from 'react';
import { Console } from './Console';
import { redirectToLogin, useSession } from './auth';
import { LoginPage } from './pages/LoginPage';
import { loginReturnPath, navigate, useRoute, useSearchParams } from './router';

/**
 * Chooses the page by the stored session: the login page without one, the console with one. Two
 * addresses never stay: a protected page without a session, and the login page with one.
 */
export function Root() {
  const session = useSession();
  const onLogin = useRoute().name === 'login';
  const [params] = useSearchParams();

  // Before the first paint, so the wrong page never flashes.
  useLayoutEffect(() => {
    if (!session) {
      redirectToLogin();
    } else if (onLogin) {
      // Back to the page the visitor came from, when it is one of ours; the address is swapped in place,
      // so Back does not return to the login page.
      navigate(loginReturnPath(params.get('next')) ?? '/', { replace: true });
    }
  }, [session, onLogin, params]);

  // The console is keyed by the token: a changed token is another session (a tab signed in again), and
  // nothing of the old one may stay on screen or in memory. Leaving it unmounts the whole tree, message
  // toasts and drawers included.
  if (!session) return <LoginPage />;
  if (onLogin) return null;
  return <Console key={session.token} />;
}
