import {
  ApiOutlined,
  AuditOutlined,
  BookOutlined,
  BranchesOutlined,
  DashboardOutlined,
  FileTextOutlined,
  FolderOutlined,
  HistoryOutlined,
  InboxOutlined,
  OrderedListOutlined,
  PaperClipOutlined,
  RobotOutlined,
  SettingOutlined,
  TeamOutlined,
  ToolOutlined,
  UserSwitchOutlined,
  WechatWorkOutlined,
} from '@ant-design/icons';
import { Menu, Typography } from 'antd';
import type { MenuProps } from 'antd';
import { useEffect, useState, type CSSProperties, type ReactNode } from 'react';
import { GROUP_OF, navigate, type Route } from '../router';

const { Text } = Typography;

/** Shown in the console: the Chinese name first, the English name below it in the brand block. */
export const BRAND = '何不问智械';
export const BRAND_EN = 'Why Not Ask Bot';

/** Sizes published as webui/public/logo-<size>.png; the Python console serves each at the site root. */
export type LogoSize = 16 | 32 | 48 | 64 | 128 | 180 | 192 | 256 | 512;

export const logoUrl = (size: LogoSize) => `/logo-${size}.png`;

export const NAV_ITEMS: MenuProps['items'] = [
  { key: '/', icon: <DashboardOutlined />, label: '总览' },
  {
    key: 'bot',
    icon: <RobotOutlined />,
    label: 'Bot',
    children: [
      { key: '/bots', icon: <WechatWorkOutlined />, label: '机器人管理' },
      { key: '/reviews', icon: <AuditOutlined />, label: '审核记录' },
      { key: '/inbound', icon: <InboxOutlined />, label: '消息入站记录' },
      { key: '/task-queue', icon: <OrderedListOutlined />, label: '任务队列' },
      { key: '/sessions', icon: <RobotOutlined />, label: '会话记录' },
      { key: '/im-users', icon: <TeamOutlined />, label: 'IM 用户' },
      { key: '/attachments', icon: <PaperClipOutlined />, label: '附件' },
    ],
  },
  {
    key: 'system',
    icon: <SettingOutlined />,
    label: '系统管理',
    // 配置项按首次配置的顺序排列：模型 → 提示词 → 意图审核器 → 资源 → 角色；Bot 与会话授权在各自的页面里。
    children: [
      { key: '/configuration-guide', icon: <BookOutlined />, label: '配置指引' },
      { key: '/models', icon: <ApiOutlined />, label: '模型对接' },
      { key: '/prompts', icon: <FileTextOutlined />, label: '提示词' },
      { key: '/intent-review', icon: <BranchesOutlined />, label: '意图审核器' },
      { key: '/resources', icon: <FolderOutlined />, label: '资源' },
      { key: '/roles', icon: <UserSwitchOutlined />, label: '角色' },
      { key: '/system-settings', icon: <ToolOutlined />, label: '系统设置' },
      { key: '/scheduled-tasks', icon: <HistoryOutlined />, label: '定时任务记录' },
    ],
  },
];

/** Shared by the desktop sider and the mobile navigation drawer. */
export function NavMenu({ route, onNavigate, style }: { route: Route; onNavigate?: () => void; style?: CSSProperties }) {
  const [openKeys, setOpenKeys] = useState<string[]>(['bot']);

  useEffect(() => {
    const group = GROUP_OF[route.path];
    if (group) setOpenKeys((keys) => (keys.includes(group) ? keys : [...keys, group]));
  }, [route.path]);

  return (
    <Menu
      theme="dark"
      mode="inline"
      style={style}
      items={NAV_ITEMS}
      selectedKeys={[route.path]}
      openKeys={openKeys}
      onOpenChange={setOpenKeys}
      onClick={({ key }) => {
        if (key.startsWith('/')) navigate(key);
        onNavigate?.();
      }}
    />
  );
}

/** The product logo; a missing file (a build without webui/public) falls back to the robot icon. */
export function Logo({ size, className, alt }: { size: LogoSize; className?: string; alt?: string }) {
  const [failed, setFailed] = useState(false);
  if (failed) return <RobotOutlined className={className} />;
  return (
    <img className={className} src={logoUrl(size)} width={size} height={size} alt={alt ?? ''} onError={() => setFailed(true)} />
  );
}

/** Shared by the desktop sider and the mobile navigation drawer. */
export function Brand({ collapsed = false }: { collapsed?: boolean }) {
  return (
    <div className={collapsed ? 'brand brand-collapsed' : 'brand'}>
      <Logo size={48} className="brand-logo" alt="" />
      {!collapsed && (
        <span className="brand-names">
          <Text className="brand-text">{BRAND}</Text>
          <Text className="brand-subtext">{BRAND_EN}</Text>
        </span>
      )}
    </div>
  );
}
