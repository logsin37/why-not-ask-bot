/**
 * /login: the sign-in page. It is plain HTML and CSS on purpose, because Root.tsx shows it before the
 * console and its UI library are loaded. Layout, interactions and breakpoints follow the design draft.
 */
import {
  useEffect,
  useRef,
  useState,
  type CSSProperties,
  type FormEvent,
  type KeyboardEvent as ReactKeyboardEvent,
  type MouseEvent,
  type RefObject,
} from 'react';
import { ApiError, api, isAbortError } from '../api';
import { readRememberedUsername, rememberUsername, saveSession } from '../auth';
import { loginReturnPath, navigate } from '../router';
import './login.css';

const PAGE_TITLE = '登录管理台 · 何不问智械 Why Not Ask Bot';

interface ProjectLinkProps {
  label: string;
  href: string;
  path: string;
}

/** 右上角的项目链接；窄屏只显示图标。 */
const GITHUB: ProjectLinkProps = {
  label: 'GitHub',
  href: 'https://github.com/logsin37/why-not-ask-bot',
  path: 'M12 .7a11.5 11.5 0 0 0-3.64 22.41c.58.11.79-.24.79-.55v-2.14c-3.22.7-3.89-1.37-3.89-1.37-.52-1.34-1.28-1.7-1.28-1.7-1.05-.72.08-.7.08-.7 1.15.08 1.76 1.2 1.76 1.2 1.03 1.77 2.7 1.26 3.36.96.1-.75.4-1.25.73-1.54-2.56-.29-5.25-1.28-5.25-5.68 0-1.26.45-2.29 1.19-3.1-.12-.3-.52-1.46.11-3.05 0 0 .97-.31 3.17 1.18a11.02 11.02 0 0 1 5.78 0c2.2-1.49 3.17-1.18 3.17-1.18.63 1.59.23 2.75.11 3.05.74.81 1.19 1.84 1.19 3.1 0 4.41-2.7 5.39-5.27 5.68.42.36.79 1.06.79 2.14v3.15c0 .31.21.66.8.55A11.5 11.5 0 0 0 12 .7Z',
};

// Gitee 图标取自 simple-icons（CC0）。
const GITEE: ProjectLinkProps = {
  label: 'Gitee',
  href: 'https://gitee.com/logsin37/why-not-ask-bot',
  path: 'M11.984 0A12 12 0 0 0 0 12a12 12 0 0 0 12 12 12 12 0 0 0 12-12A12 12 0 0 0 12 0a12 12 0 0 0-.016 0zm6.09 5.333c.328 0 .593.266.592.593v1.482a.594.594 0 0 1-.593.592H9.777c-.982 0-1.778.796-1.778 1.778v5.63c0 .327.266.592.593.592h5.63c.982 0 1.778-.796 1.778-1.778v-.296a.593.593 0 0 0-.592-.593h-4.15a.592.592 0 0 1-.592-.592v-1.482a.593.593 0 0 1 .593-.592h6.815c.327 0 .593.265.593.592v3.408a4 4 0 0 1-4 4H5.926a.593.593 0 0 1-.593-.593V9.778a4.444 4.444 0 0 1 4.445-4.444h8.296Z',
};

/** 星光的静态定位：delay 错开闪烁，size 为更大的光点。 */
const LIGHTS: Array<{ x: string; y: string; delay?: string; size?: string }> = [
  { x: '12%', y: '27%', delay: '-3s' },
  { x: '34%', y: '10%', size: '2px' },
  { x: '48%', y: '17%', delay: '-1.5s' },
  { x: '50%', y: '51%', delay: '-4.5s', size: '2px' },
  { x: '53.5%', y: '36%', delay: '-1s', size: '2px' },
  { x: '78%', y: '13%', delay: '-3s', size: '2px' },
  { x: '91%', y: '63%', delay: '-2s' },
  { x: '95%', y: '39%', delay: '-4s', size: '2px' },
];

const NO_ERROR = { username: '', password: '' };

function typed(ref: RefObject<HTMLInputElement | null>): string {
  return ref.current?.value ?? '';
}

function ProjectLink({ label, href, path }: ProjectLinkProps) {
  return (
    <a href={href} target="_blank" rel="noopener noreferrer" aria-label={`${label} 项目（在新标签页打开）`} title={label}>
      <svg width="21" height="21" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><path d={path} /></svg>
      <span className="login-label" lang="en">{label}</span>
    </a>
  );
}

export function LoginPage() {
  const [remembered] = useState(readRememberedUsername);
  const [remember, setRemember] = useState(() => remembered !== '');
  const [errors, setErrors] = useState(NO_ERROR);
  const [notice, setNotice] = useState('');
  const [storageNote, setStorageNote] = useState(false);
  const [caps, setCaps] = useState(false);
  const [show, setShow] = useState(false);
  const [busy, setBusy] = useState(false);
  const usernameRef = useRef<HTMLInputElement>(null);
  const passwordRef = useRef<HTMLInputElement>(null);
  const mounted = useRef(true);

  // 深色页面：挂载期间根元素随之变深，标题换成本页的；离开时还原。
  useEffect(() => {
    const root = document.documentElement;
    const title = document.title;
    root.classList.add('login-active');
    document.title = PAGE_TITLE;
    return () => {
      root.classList.remove('login-active');
      document.title = title;
    };
  }, []);

  // 密码离开视线就重新遮住；页面进入缓存前清空密码。
  useEffect(() => {
    mounted.current = true;
    const hide = () => setShow(false);
    const onKey = (event: KeyboardEvent) => {
      if (event.key === 'Escape') hide();
    };
    const onVisibility = () => {
      if (document.hidden) hide();
    };
    const onPageHide = () => {
      if (passwordRef.current) passwordRef.current.value = '';
      hide();
    };
    document.addEventListener('keydown', onKey);
    document.addEventListener('visibilitychange', onVisibility);
    window.addEventListener('pagehide', onPageHide);
    return () => {
      mounted.current = false;
      document.removeEventListener('keydown', onKey);
      document.removeEventListener('visibilitychange', onVisibility);
      window.removeEventListener('pagehide', onPageHide);
    };
  }, []);

  const toggleRemember = (checked: boolean) => {
    setRemember(checked);
    // 先落盘（选中就存当时的用户名，取消就删），再决定是否提示；存不进去不影响登录。
    const saved = rememberUsername(checked ? typed(usernameRef) : null);
    setStorageNote(checked && !saved);
  };

  const submit = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (busy) return;
    // 用户名原样提交：服务端允许两端带空格的用户名，trim 只用来判断是否为空。
    const username = typed(usernameRef);
    const password = typed(passwordRef);
    const missing = { username: username.trim() ? '' : '请填写用户名', password: password ? '' : '请填写密码' };
    setErrors(missing);
    if (missing.username || missing.password) {
      (missing.username ? usernameRef : passwordRef).current?.focus();
      return;
    }
    setShow(false);
    setNotice('');
    setStorageNote(false);
    setBusy(true);
    try {
      const result = await api.login({ username, password });
      if (!mounted.current) return;
      rememberUsername(remember ? username : null);
      if (saveSession(result)) {
        // 回到进入登录页之前的站内页面；地址原地替换，后退不会回到登录页。
        const next = new URLSearchParams(window.location.search).get('next');
        navigate(loginReturnPath(next) ?? '/', { replace: true });
        return;
      }
      setNotice('浏览器禁止了本地存储，无法保持登录。请允许此站点使用本地存储后重试。');
    } catch (error) {
      if (!mounted.current || isAbortError(error)) return;
      if (error instanceof ApiError && error.status === 401) {
        // 账号或密码不对：留在本页，密码框重新聚焦。
        setErrors({ username: '', password: '用户名或密码不正确' });
        passwordRef.current?.focus({ preventScroll: true });
      } else {
        setNotice(error instanceof Error ? error.message : '登录失败，请稍后重试。');
      }
    }
    setBusy(false);
  };

  /** 点击输入框空白处时聚焦到输入框；按钮自己处理点击。 */
  const focusField = (ref: RefObject<HTMLInputElement | null>) => (event: MouseEvent<HTMLElement>) => {
    if (!(event.target as HTMLElement).closest('button')) ref.current?.focus();
  };

  const onPasswordKey = (event: ReactKeyboardEvent<HTMLInputElement>) => setCaps(event.getModifierState?.('CapsLock') ?? false);

  return (
    <div className="login-page">
      <header className="login-top">
        <div className="login-brand">
          <svg className="login-insignia" viewBox="0 0 56 50" aria-hidden="true">
            <defs>
              <linearGradient id="login-metal" x1=".12" y1="0" x2=".7" y2="1">
                <stop stopColor="#fff0bf"/><stop offset="1" stopColor="#efb965"/>
              </linearGradient>
            </defs>
            <g stroke="url(#login-metal)" strokeLinejoin="round" strokeLinecap="round" fill="none">
              <path strokeWidth="2.9" d="M4 11 13 4.5h30L52 11l-1 3H5z"/>
              <path d="M21.5 14 23 5c.3-1.6 1-2.3 2.7-2.3h4.6c1.7 0 2.5.7 2.7 2.3l1.5 9" strokeWidth="2.25"/>
              <path d="M7 15v9m42-9v9M14 15v3m7-3v3m7-3v3m7-3v3m7-3v3" strokeWidth="2.5"/>
              <rect x="8.5" y="22.2" width="39" height="23.5" rx="10.5" strokeWidth="3.2"/>
              <path d="M8.5 30H7a3.5 3.5 0 0 0-3.5 3.5v2A3.5 3.5 0 0 0 7 39h1.5m39-9H49a3.5 3.5 0 0 1 3.5 3.5v2A3.5 3.5 0 0 1 49 39h-1.5" strokeWidth="2.5"/>
              <path d="M19.5 31.8v4.1m17-4.1v4.1" strokeWidth="3.8"/>
              <path d="M25 36q3 3.6 6 0" strokeWidth="2.4"/>
            </g>
            <g fill="#ffdc98"><circle cx="28" cy="8.5" r="2.1"/><circle cx="7" cy="24" r="2"/><circle cx="49" cy="24" r="2"/></g>
          </svg>
          <div><strong className="login-brand-title">何不问智械</strong><span className="login-brand-en" lang="en">WHY NOT ASK BOT</span></div>
        </div>
        <nav className="login-links" aria-label="项目链接">
          <ProjectLink {...GITHUB} />
          <span className="login-separator" aria-hidden="true"></span>
          <ProjectLink {...GITEE} />
        </nav>
      </header>
      <main className="login-main">
        <div className="login-sky" aria-hidden="true">
          <div className="login-scene"></div>
          <div className="login-lights">
            {LIGHTS.map((light) => (
              <i key={`${light.x}-${light.y}`} style={{ '--x': light.x, '--y': light.y, '--t': light.delay, '--d': light.size } as CSSProperties} />
            ))}
          </div>
        </div>

        <section className="login-panel" aria-labelledby="login-title">
          <div className="login-ornament" aria-hidden="true">
            <svg viewBox="0 0 176 102" fill="none">
              <defs>
                <linearGradient id="login-cloud" x1="0" x2="1" y1="1" y2="0">
                  <stop stopColor="#ecb865" stopOpacity=".02"/><stop offset=".55" stopColor="#f7cd85" stopOpacity=".48"/><stop offset="1" stopColor="#ffdda0" stopOpacity=".12"/>
                </linearGradient>
              </defs>
              <g stroke="url(#login-cloud)" strokeWidth="1.3" strokeLinecap="round">
                <path d="M5 68c12 0 20-7 30-9 12-2 15 2 27-1 5-8 16-12 26-9 4-13 16-20 28-17 13-28 54-23 65 1"/>
                <path d="M18 71c10-1 15-7 25-7 13 0 19 4 29-4 6-5 12-6 19-4 8 2 16-3 14-8-2-5-9-1-5 2"/>
                <path d="M89 49c6-9 17-10 22-4 7 10-3 20-16 18-10-2-17-1-24 4-8 5-16 5-25 4"/>
                <path d="M113 40c12-1 12-14 29-17 13-2 25 4 29 15 10 0 16 3 22 7"/>
                <path d="M71 76c13-12 36 3 47-14 6-9 0-23 21-30 13-4 23 3 26 13 8-1 17 2 22 9"/>
                <path d="M101 77c12 1 23-6 26-15 2-5 1-16 13-20 10-3 17 4 14 11-2 6-11 7-14 3-3-5 4-8 6-4"/>
                <path d="M118 83c15-2 16-14 30-16 8-1 12-11 18-13 8-2 16 3 20 7"/>
                <path d="M143 82c11-8 16-2 23-9 8-8 15-4 21-2"/>
              </g>
              <path fill="#ffdb96" opacity=".85" d="M62 23c1.1 6.7 2.2 7.8 8.6 9-6.4 1.1-7.5 2.3-8.6 9-1-6.7-2.2-7.9-8.5-9 6.3-1.2 7.5-2.3 8.5-9Z"/>
              <circle cx="85" cy="16" r="1.65" fill="#efc586" opacity=".65"/>
            </svg>
          </div>
          <div className="login-entry">
            <h1 className="login-heading" id="login-title">欢迎回来</h1>
            <p className="login-subtitle">登录何不问智械管理台</p>
            <form id="login" className="login-form" noValidate autoComplete="off" aria-busy={busy} onSubmit={(event) => void submit(event)}>
              <div className={errors.username ? 'login-field login-invalid' : 'login-field'}>
                <div className="login-field-head">
                  <label htmlFor="username">用户名</label>
                  <span role="alert" className="login-error" id="name-error">{errors.username}</span>
                </div>
                <div className="login-control" onClick={focusField(usernameRef)}>
                  <svg className="login-icon" viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="7.5" r="4"/><path d="M4.5 21v-1a6 6 0 0 1 6-6h3a6 6 0 0 1 6 6v1"/></svg>
                  <input id="username" ref={usernameRef} type="text" required placeholder="请输入用户名" autoCapitalize="none" spellCheck={false} autoComplete="off" autoCorrect="off" aria-describedby="name-error" aria-invalid={!!errors.username} enterKeyHint="next" readOnly={busy} defaultValue={remembered}
                    onInput={() => setErrors((prev) => (prev.username ? { ...prev, username: '' } : prev))} />
                </div>
              </div>
              <div className={errors.password ? 'login-field login-invalid' : 'login-field'}>
                <div className="login-field-head">
                  <label htmlFor="password">密码</label>
                  <span className="login-caps" id="caps" role="status" hidden={!caps}>大写锁定已开启</span>
                  <span role="alert" className="login-error" id="password-error">{errors.password}</span>
                </div>
                <div className="login-control" onClick={focusField(passwordRef)}>
                  <svg className="login-icon" viewBox="0 0 24 24" aria-hidden="true"><rect x="4.5" y="10.5" width="15" height="11" rx="2.5"/><path d="M7.5 10.5V7a4.5 4.5 0 1 1 9 0v3.5M12 15v2"/></svg>
                  <input id="password" ref={passwordRef} type={show ? 'text' : 'password'} required placeholder="请输入密码" autoComplete="off" spellCheck={false} autoCapitalize="none" autoCorrect="off" aria-describedby="password-error caps" aria-invalid={!!errors.password} enterKeyHint="go" readOnly={busy}
                    onKeyUp={onPasswordKey} onKeyDown={onPasswordKey} onBlur={() => setCaps(false)}
                    onInput={() => setErrors((prev) => (prev.password ? { ...prev, password: '' } : prev))} />
                  <button type="button" className="login-reveal" aria-controls="password" aria-pressed={show} aria-label={show ? '隐藏密码' : '显示密码'} title={show ? '隐藏密码' : '显示密码'} disabled={busy}
                    onMouseDown={(event) => { if (document.activeElement === passwordRef.current) event.preventDefault(); }}
                    onClick={() => setShow((visible) => !visible)}>
                    <svg className="login-icon" viewBox="0 0 24 24" aria-hidden="true">
                      <g className="login-slash"><path d="m3 3 18 18M10.6 5.2 12 5c6.5 0 10.5 7 10.5 7s-1.2 2.2-3.3 4.1M6.1 6.9C3.2 8.9 1.5 12 1.5 12s4 7 10.5 7a10.6 10.6 0 0 0 5.7-1.7M9.9 9.9a3 3 0 0 0 4.2 4.2"/></g>
                      <g className="login-open-eye"><path d="M1.5 12S5.5 5 12 5s10.5 7 10.5 7S18.5 19 12 19 1.5 12 1.5 12Z"/><circle cx="12" cy="12" r="3"/></g>
                    </svg>
                  </button>
                </div>
              </div>
              <label className="login-remember">
                <input type="checkbox" checked={remember} disabled={busy} onChange={(event) => toggleRemember(event.target.checked)} />
                <span className="login-box" aria-hidden="true"><svg className="login-icon" viewBox="0 0 24 24"><path d="m5 12.5 4.2 4.2L19 7"/></svg></span>
                记住用户名
              </label>
              <button type="submit" className="login-action" disabled={busy} aria-live="polite">{busy ? '登录中…' : '登录'}</button>
              {notice && <p className="login-notice login-notice-error" role="alert">{notice}</p>}
              {storageNote && <p className="login-notice" id="storage-note" role="status">此浏览器暂时无法记住用户名。</p>}
            </form>
          </div>
        </section>
      </main>
      <footer className="login-bottom"><span lang="en">© 2026 Why Not Ask Bot</span></footer>
    </div>
  );
}
