import { createRoot } from 'react-dom/client';
import { App as AntApp, ConfigProvider } from 'antd';
import zhCN from 'antd/locale/zh_CN';
import { bootstrapAuth, readCspNonce } from './auth';
import { configureAuth } from './api';
import { App } from './App';
import './style.css';

configureAuth(bootstrapAuth());

createRoot(document.getElementById('root')!).render(
  <ConfigProvider locale={zhCN} csp={{ nonce: readCspNonce() }} theme={{ token: { borderRadius: 6 } }}>
    <AntApp>
      <App />
    </AntApp>
  </ConfigProvider>,
);
