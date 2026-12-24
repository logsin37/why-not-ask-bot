import { MenuOutlined } from '@ant-design/icons';
import { Badge, Breadcrumb, Button, Drawer, Grid, Layout, Result, Space, Typography } from 'antd';
import { lazy, Suspense, useEffect, useState, type ReactNode } from 'react';
import { request } from './api';
import { AccountMenu } from './components/AccountMenu';
import { BRAND, Brand, Logo, NavMenu } from './components/NavMenu';
import { ErrorBoundary } from './components/ErrorBoundary';
import { ReviewDrawerProvider } from './components/ReviewDrawer';
import { GROUP_OF, GROUP_TITLES, useRoute, type RouteName } from './router';
import { OverviewPage } from './pages/OverviewPage';

const BotsPage = lazy(() => import('./pages/BotsPage').then((m) => ({ default: m.BotsPage })));
const ReviewsPage = lazy(() => import('./pages/ReviewsPage').then((m) => ({ default: m.ReviewsPage })));
const InboundPage = lazy(() => import('./pages/InboundPage').then((m) => ({ default: m.InboundPage })));
const TaskQueuePage = lazy(() => import('./pages/TaskQueuePage').then((m) => ({ default: m.TaskQueuePage })));
const SessionsPage = lazy(() => import('./pages/SessionsPage').then((m) => ({ default: m.SessionsPage })));
const ImUsersPage = lazy(() => import('./pages/ImUsersPage').then((m) => ({ default: m.ImUsersPage })));
const AttachmentsPage = lazy(() => import('./pages/AttachmentsPage').then((m) => ({ default: m.AttachmentsPage })));
const SettingsPage = lazy(() => import('./pages/SettingsPage').then((m) => ({ default: m.SettingsPage })));
const ScheduledTasksPage = lazy(() => import('./pages/ScheduledTasksPage').then((m) => ({ default: m.ScheduledTasksPage })));
const ConfigurationGuidePage = lazy(() => import('./pages/ConfigurationGuidePage').then((m) => ({ default: m.ConfigurationGuidePage })));
const ModelsPage = lazy(() => import('./pages/ModelsPage').then((m) => ({ default: m.ModelsPage })));
const PromptsPage = lazy(() => import('./pages/PromptsPage').then((m) => ({ default: m.PromptsPage })));
const IntentReviewPage = lazy(() => import('./pages/IntentReviewPage').then((m) => ({ default: m.IntentReviewPage })));
const ResourcesPage = lazy(() => import('./pages/ResourcesPage').then((m) => ({ default: m.ResourcesPage })));
const RolesPage = lazy(() => import('./pages/RolesPage').then((m) => ({ default: m.RolesPage })));

type Status = { running: boolean; busy: boolean; error: string };

function ServiceStatus() {
  const [state, setState] = useState<Status>();
  const [failed, setFailed] = useState(false);
  useEffect(() => {
    const controller = new AbortController();
    let pending = false;
    const refresh = async () => {
      if (pending || document.visibilityState !== 'visible') return;
      pending = true;
      try {
        const data = await request<Status>('/status', { signal: controller.signal });
        if (!controller.signal.aborted) {
          setState(data);
          setFailed(false);
        }
      } catch {
        if (!controller.signal.aborted) setFailed(true);
      } finally {
        pending = false;
      }
    };
    void refresh();
    const interval = window.setInterval(refresh, 10000);
    document.addEventListener('visibilitychange', refresh);
    return () => {
      controller.abort();
      window.clearInterval(interval);
      document.removeEventListener('visibilitychange', refresh);
    };
  }, []);
  if (failed) return <Badge status="error" text="管理端失联" />;
  if (!state) return <Badge status="default" text="正在连接" />;
  if (state.error) return <Badge status="error" text="桥接异常" />;
  if (state.busy) return <Badge status="processing" text="正在启动" />;
  return <Badge status={state.running ? 'success' : 'default'} text={state.running ? '桥接运行中' : '桥接已停止'} />;
}

export function App() {
  const route = useRoute();
  const [mobileMenu, setMobileMenu] = useState(false);
  const screens = Grid.useBreakpoint();
  const mobile = !screens.lg;
  const pages: Record<RouteName, ReactNode> = {
    overview: <OverviewPage />,
    bots: <BotsPage />,
    reviews: <ReviewsPage />,
    inbound: <InboundPage />,
    'task-queue': <TaskQueuePage />,
    sessions: <SessionsPage />,
    'im-users': <ImUsersPage />,
    attachments: <AttachmentsPage />,
    'system-settings': <SettingsPage />,
    'scheduled-tasks': <ScheduledTasksPage />,
    'configuration-guide': <ConfigurationGuidePage />,
    models: <ModelsPage />,
    prompts: <PromptsPage />,
    'intent-review': <IntentReviewPage />,
    resources: <ResourcesPage />,
    roles: <RolesPage />,
    // /login is handled before this shell renders (Root.tsx); it is listed only to complete the route names.
    login: <Result status="404" title="页面不存在" />,
    'not-found': <Result status="404" title="页面不存在" />,
  };
  const group = GROUP_OF[route.path];

  return (
    <ReviewDrawerProvider>
      <Layout className="app-layout">
        {!mobile && (
          <Layout.Sider width={224} className="app-sider">
            <Brand />
            <NavMenu route={route} />
          </Layout.Sider>
        )}
        <Drawer title={<Space><Logo size={32} className="drawer-logo" />{BRAND}</Space>} placement="left" open={mobileMenu && mobile}
          onClose={() => setMobileMenu(false)} styles={{ body: { padding: 0, background: '#001529' } }}>
          <NavMenu route={route} onNavigate={() => setMobileMenu(false)} />
        </Drawer>
        <Layout className="app-main">
          <Layout.Header className="app-header">
            <Space>
              {mobile && <Button type="text" icon={<MenuOutlined />} aria-label="打开菜单" onClick={() => setMobileMenu(true)} />}
              <Breadcrumb items={[
                { title: BRAND },
                ...(group ? [{ title: GROUP_TITLES[group] ?? group }] : []),
                { title: route.title },
              ]} />
            </Space>
            <Space>
              <ServiceStatus />
              <AccountMenu />
            </Space>
          </Layout.Header>
          <Layout.Content className="app-content">
            <ErrorBoundary key={route.name}>
              <Suspense fallback={<Typography.Text type="secondary">正在加载页面…</Typography.Text>}>
                {pages[route.name]}
              </Suspense>
            </ErrorBoundary>
          </Layout.Content>
        </Layout>
      </Layout>
    </ReviewDrawerProvider>
  );
}
