import {
  AuditOutlined,
  DashboardOutlined,
  InboxOutlined,
  OrderedListOutlined,
  PaperClipOutlined,
  RobotOutlined,
  SafetyCertificateOutlined,
  SettingOutlined,
  TeamOutlined,
  WechatWorkOutlined,
} from '@ant-design/icons';
import { Menu, Typography } from 'antd';
import type { MenuProps } from 'antd';
import { useEffect, useState, type CSSProperties, type ReactNode } from 'react';
import { GROUP_OF, navigate, type Route } from '../router';

const { Text } = Typography;

export const BRAND = 'Why Not Ask Bot';

export const NAV_ITEMS: MenuProps['items'] = [
  { key: '/', icon: <DashboardOutlined />, label: '总览' },
  {
    key: 'bot',
    icon: <RobotOutlined />,
    label: 'Bot',
    children: [
      { key: '/bots', icon: <WechatWorkOutlined />, label: '机器人管理' },
      { key: '/reviewers', icon: <SafetyCertificateOutlined />, label: '审核器管理' },
      { key: '/reviews', icon: <AuditOutlined />, label: '审核记录' },
      { key: '/inbound', icon: <InboxOutlined />, label: '消息入站记录' },
      { key: '/task-queue', icon: <OrderedListOutlined />, label: '任务队列' },
      { key: '/sessions', icon: <RobotOutlined />, label: '会话记录' },
      { key: '/im-users', icon: <TeamOutlined />, label: 'IM 用户' },
      { key: '/attachments', icon: <PaperClipOutlined />, label: '附件' },
    ],
  },
  { key: '/settings', icon: <SettingOutlined />, label: '系统设置' },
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

export function Brand({ collapsed = false }: { collapsed?: boolean }) {
  return (
    <div className={collapsed ? 'brand brand-collapsed' : 'brand'}>
      <RobotOutlined className="brand-icon" />
      {!collapsed && <Text className="brand-text">{BRAND}</Text>}
    </div>
  );
}
