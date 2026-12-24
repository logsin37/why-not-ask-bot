import { App as AntApp, ConfigProvider } from 'antd';
import zhCN from 'antd/locale/zh_CN';
import { App } from './App';
import { readCspNonce } from './auth';
import './style.css';

/** The signed-in console with its UI library; Root.tsx loads it only for a visitor with a session. */
export function Console() {
  return (
    <ConfigProvider locale={zhCN} csp={{ nonce: readCspNonce() }} theme={{ token: { borderRadius: 6 } }}>
      <AntApp>
        <App />
      </AntApp>
    </ConfigProvider>
  );
}
