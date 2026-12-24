import { Alert, Card, Empty, Flex, Skeleton, Typography } from 'antd';
import { api } from '../api';
import { ConfigObject, ConfigSection, collectNotices, sectionError } from '../components/ConfigView';
import { LoadError, PageHeader, RefreshButton } from '../components/layout';
import { isPlainObject } from '../format';
import { useRequest } from '../hooks';
import { fieldLabel } from '../labels';
import type { SystemSettings } from '../types';

const { Text, Paragraph } = Typography;

function SettingsView({ data }: { data: SystemSettings }) {
  const notices = collectNotices(data);
  const paths = isPlainObject(data.paths) ? data.paths : null;
  const config = data.config;
  const sections: Array<[string, unknown]> = isPlainObject(config) ? Object.entries(config) : [];
  const configError = sectionError(config) ?? (typeof config === 'string' ? config : null);

  return (
    <Flex vertical gap="middle">
      {notices.map((notice, index) => (
        <Alert key={index} type="error" showIcon message="配置读取失败" description={notice} />
      ))}
      {configError && <Alert type="error" showIcon message="配置读取失败" description={configError} />}
      {data.configured === false && (
        <Alert
          type="warning"
          showIcon
          message="尚未检测到启动配置"
          description="请先创建 config/settings.yaml，填写启动项和 encryption_key，再启动管理台。"
        />
      )}
      <Paragraph type="secondary">
        以下内容来自本机启动配置。管理端密码和 encryption_key 不会返回；模型、提示词、审核、账号、资源和角色请在对应管理页面维护。启动项修改后须重启管理服务。
      </Paragraph>
      {paths && (
        <Card size="small" title="运行目录">
          <ConfigObject value={paths} />
        </Card>
      )}
      {sections.length === 0 && !configError && (
        <Card size="small">
          <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="没有可显示的配置" />
        </Card>
      )}
      {sections.map(([key, value]) => (
        <Card
          key={key}
          size="small"
          title={
            <span>
              {fieldLabel(key)}
              <Text type="secondary" code style={{ marginLeft: 8, fontSize: 12 }}>
                {key}
              </Text>
            </span>
          }
        >
          <ConfigSection fieldKey={key} value={value} heading={false} />
        </Card>
      ))}
    </Flex>
  );
}

export function SettingsPage() {
  const state = useRequest((signal) => api.systemSettings({ signal }), []);
  return (
    <>
      <PageHeader
        title="系统设置"
        description="启动配置 settings.yaml 的只读视图，按配置分组展示。"
        extra={<RefreshButton loading={state.loading} onClick={state.reload} />}
      />
      {state.error && <LoadError error={state.error} onRetry={state.reload} />}
      {state.data && <SettingsView data={state.data} />}
      {!state.data && state.loading && <Skeleton active paragraph={{ rows: 10 }} />}
      {!state.data && !state.loading && !state.error && <Empty description="暂无配置数据" />}
    </>
  );
}
