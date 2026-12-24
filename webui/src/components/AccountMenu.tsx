import { LogoutOutlined, UserOutlined } from '@ant-design/icons';
import { App, Button, Dropdown } from 'antd';
import { useRef, useState } from 'react';
import { ApiError, api } from '../api';
import { clearSession, getSession } from '../auth';
import { LOGIN_PATH, navigate } from '../router';

/**
 * Header entry for signing out. The local session is dropped only when the server confirmed the
 * revocation, or had already forgotten it (401); a failed request keeps it and says so.
 */
export function AccountMenu() {
  const { message } = App.useApp();
  const [leaving, setLeaving] = useState(false);
  const inFlight = useRef(false);

  const signOut = async () => {
    if (inFlight.current) return;
    // The session the visitor is looking at right now is the one being ended; it is captured here so
    // that a login another tab made meanwhile is neither sent nor dropped by the answer.
    const token = getSession()?.token;
    if (!token) return;
    inFlight.current = true;
    setLeaving(true);
    try {
      await api.logout(token);
    } catch (error) {
      if (!(error instanceof ApiError && error.status === 401)) {
        // Not confirmed (network or server): the session stays, and so does the page.
        inFlight.current = false;
        setLeaving(false);
        message.error(`未能退出登录：${error instanceof Error ? error.message : String(error)} 当前仍是登录状态，可以重试。`);
        return;
      }
      // 401: the server no longer knows this session, which is an end like any other.
    }
    inFlight.current = false;
    // Drop exactly the session that was ended. True when nothing remains: only then is there
    // something to leave.
    if (clearSession(token)) {
      navigate(LOGIN_PATH, { replace: true });
      return;
    }
    // Something remains, so this page may well stay: never leave the button spinning.
    setLeaving(false);
    if (getSession()?.token === token) {
      message.error('服务端已退出登录，但浏览器不允许清除本机的登录状态。请清除本站点的数据后重新登录。');
    }
    // Otherwise a newer session (another tab signed in again) took over; the console restarts with it.
  };

  return (
    <Dropdown trigger={['click']} placement="bottomRight"
      menu={{ items: [{ key: 'logout', icon: <LogoutOutlined />, label: '退出登录' }], onClick: ({ key }) => { if (key === 'logout') void signOut(); } }}>
      <Button type="text" icon={<UserOutlined />} title="账户" aria-label="账户菜单" loading={leaving} />
    </Dropdown>
  );
}
