import { CopyOutlined } from '@ant-design/icons';
import { Alert, Card, Flex, Skeleton, Tabs, Typography } from 'antd';
import { api } from '../api';
import { LoadError, PageHeader, RefreshButton } from '../components/layout';
import { MarkdownView } from '../components/Markdown';
import { readFilter, useRequest } from '../hooks';
import { useSearchParams } from '../router';
import type { ConfigGuideAudience } from '../types';

const { Text } = Typography;

const TAB_PARAM = 'tab';
const AI_TAB = 'ai';

function GuidePane({ audience }: { audience: ConfigGuideAudience }) {
  const state = useRequest((signal) => api.configGuide(audience, { signal }), []);
  return (
    <Card
      size="small"
      title={audience === 'ai' ? 'AI 版指引' : '人类版指引'}
      extra={
        <Flex align="center" gap="small">
          {state.data ? (
            <Text copyable={{ text: state.data, tooltips: ['复制指引的 Markdown 原文', '已复制'] }} style={{ fontSize: 12 }}>
              <CopyOutlined /> 复制指引
            </Text>
          ) : null}
          <RefreshButton loading={state.loading} onClick={state.reload} />
        </Flex>
      }
    >
      {state.error && <LoadError error={state.error} onRetry={state.reload} title="配置指引加载失败" />}
      {!state.error && !state.data && <Skeleton active paragraph={{ rows: 14 }} />}
      {state.data && <MarkdownView source={state.data} emptyText="配置指引内容为空" />}
    </Card>
  );
}

export function ConfigurationGuidePage() {
  const [params, setParams] = useSearchParams();
  const activeKey = readFilter(params, TAB_PARAM) === AI_TAB ? AI_TAB : 'human';
  return (
    <>
      <PageHeader title="配置指引" description="管理台配置的分步说明：人类版给操作者自己看，AI 版给代替操作者执行配置的 Harness。" />
      {/* Each pane fetches its guide when it opens, so a reload always shows the current text. */}
      <Tabs
        activeKey={activeKey}
        onChange={(key) => setParams({ tab: key === AI_TAB ? AI_TAB : undefined })}
        destroyOnHidden
        items={[
          { key: 'human', label: '人类版', children: <GuidePane audience="human" /> },
          {
            key: AI_TAB,
            label: 'AI 版',
            children: (
              <Flex vertical gap="middle">
                <Alert
                  type="info"
                  showIcon
                  message="交给 AI 前先看这里"
                  description="AI 版是人类操作指引的 Harness 版：AI 读完应先向你索要本次要配置的清单，再通过管理台接口逐项写入。本页不展示任何密钥或访问令牌，也不要把它们粘贴给 AI。"
                />
                <GuidePane audience="ai" />
              </Flex>
            ),
          },
        ]}
      />
    </>
  );
}
