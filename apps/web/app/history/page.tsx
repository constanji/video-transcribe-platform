'use client';

import { useEffect, useMemo, useRef, useState } from 'react';
import HistoryDetailPanel from '../../components/HistoryDetailPanel';
import HistoryTimeline from '../../components/HistoryTimeline';
import MeetingHistoryDetail from '../../components/MeetingHistoryDetail';
import MeetingHistoryList from '../../components/MeetingHistoryList';
import Toast from '../../components/Toast';
import TopBar from '../../components/TopBar';
import { listMeetings } from '../../lib/meeting-api';
import { api } from '../../lib/api';
import { getStoredUser, type AuthUser } from '../../lib/auth';
import { isImageRecord } from '../../lib/media-kind';
import type { MeetingHistoryItem, Platform, Template, VideoAsset } from '../../lib/types';
import AppSelect from '../../components/AppSelect';

export default function HistoryPage() {
  // 初始值必须 SSR 安全（window 在服务端预渲染时不存在）；URL 参数在挂载后读取。
  // video = 通用解析；meeting = 控制台会议纪要；agent = Agent 平台发起的转写。
  const [tab, setTab] = useState<'video' | 'meeting' | 'agent'>('video');
  const [items, setItems] = useState<VideoAsset[]>([]);
  const [meetings, setMeetings] = useState<MeetingHistoryItem[]>([]);
  const [selectedMeeting, setSelectedMeeting] = useState<MeetingHistoryItem>();
  const [platforms, setPlatforms] = useState<Platform[]>([]);
  const [templates, setTemplates] = useState<Template[]>([]);
  const [selected, setSelected] = useState<VideoAsset>();
  const [q, setQ] = useState('');
  const [platform, setPlatform] = useState('');
  const [jobType, setJobType] = useState('');
  const [status, setStatus] = useState('');
  const [view, setView] = useState<'all' | 'video' | 'summary'>('all');
  const [media, setMedia] = useState<'all' | 'video' | 'image'>('all');
  const [meetingQuery, setMeetingQuery] = useState('');
  // admin 专属：按归属用户筛选会议历史（普通用户恒看自己的，不展示该筛选器）
  const [ownerFilter, setOwnerFilter] = useState('');
  const [users, setUsers] = useState<AuthUser[]>([]);
  const [deletingId, setDeletingId] = useState<string | null>(null);
  const [toast, setToast] = useState('');
  const isAdmin = getStoredUser()?.role === 'admin';

  async function load() {
    const params = new URLSearchParams();
    if (q) params.set('q', q);
    if (platform) params.set('platform', platform);
    if (jobType) params.set('job_type', jobType);
    if (status) params.set('status', status);
    const data = await api<VideoAsset[]>(`/api/history?${params.toString()}`);
    setItems(data);
    const queryId = new URLSearchParams(window.location.search).get('video');
    const next = data.find((item) => item.id === (queryId || selected?.id)) || data[0];
    if (next) {
      const detail = await api<VideoAsset>(`/api/history/${next.id}`).catch(() => next);
      setSelected(detail);
    } else {
      setSelected(undefined);
    }
  }

  async function loadMeetings(
    query = '',
    source: 'agent' | 'web' = tab === 'agent' ? 'agent' : 'web',
    owner = ownerFilter,
  ) {
    const data = await listMeetings(query, source, owner || undefined).catch(() => []);
    setMeetings(data);
    if (data.length > 0) {
      // 支持 /history?tab=meeting&meeting=<id> 深链：主页会议卡片点击后直达该会议详情。
      const queryMeeting = new URLSearchParams(window.location.search).get('meeting');
      setSelectedMeeting((prev) => {
        const wanted = data.find((item) => item.id === (queryMeeting || prev?.id));
        return wanted || data[0];
      });
    } else {
      setSelectedMeeting(undefined);
    }
  }

  useEffect(() => {
    // ?tab=meeting / ?tab=agent 深链：hydration 完成后再切 tab，避免 SSR/客户端首帧不一致。
    const params = new URLSearchParams(window.location.search);
    const wantedTab = params.get('tab');
    if (wantedTab === 'meeting' || wantedTab === 'agent') setTab(wantedTab);
    if (params.get('media') === 'video' || params.get('media') === 'image') setMedia(params.get('media') as 'video' | 'image');
    api<Platform[]>('/api/platforms').then(setPlatforms).catch(() => []);
    api<Template[]>('/api/templates').then(setTemplates).catch(() => []);
    // admin 才能在历史任务里按用户筛选；普通用户拿这个接口会 403，直接跳过。
    if (isAdmin) api<AuthUser[]>('/api/admin/users').then(setUsers).catch(() => []);
    load().catch(() => setItems([]));
    loadMeetings();
  }, []);

  // 轮询/检索回调里读最新筛选条件，避免闭包捕获旧值。
  const meetingQueryRef = useRef('');
  const ownerFilterRef = useRef('');
  useEffect(() => {
    if (tab === 'video') return;
    // 轮询带上当前检索词与用户筛选，避免定时刷新覆盖搜索结果。
    const timer = window.setInterval(
      () => void loadMeetings(meetingQueryRef.current, tab === 'agent' ? 'agent' : 'web', ownerFilterRef.current),
      15000,
    );
    return () => window.clearInterval(timer);
  }, [tab]);

  useEffect(() => {
    if (tab === 'video') return;
    meetingQueryRef.current = meetingQuery;
    ownerFilterRef.current = ownerFilter;
    const timer = window.setTimeout(
      () => void loadMeetings(meetingQuery, tab === 'agent' ? 'agent' : 'web', ownerFilter),
      250,
    );
    return () => window.clearTimeout(timer);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [meetingQuery, tab, ownerFilter]);

  const selectedJobRunning = Boolean(selected?.jobs?.some((job) => !['completed', 'failed', 'cancelled'].includes(job.status)));
  useEffect(() => {
    if (tab !== 'video' || !selected?.id || !selectedJobRunning) return;
    const refresh = async () => {
      try {
        const detail = await api<VideoAsset>(`/api/history/${selected.id}`);
        setSelected(detail);
        setItems((current) => current.map((item) => item.id === detail.id ? { ...item, ...detail } : item));
      } catch {
        // 短暂断网时保留当前详情，下个轮询周期继续。
      }
    };
    const timer = window.setInterval(refresh, 3000);
    return () => window.clearInterval(timer);
  }, [tab, selected?.id, selectedJobRunning]);

  const filtered = useMemo(() => {
    return items.filter((item) => {
      if (view === 'summary' && !item.has_summary) return false;
      if (view === 'video' && item.has_summary) return false;
      if (media === 'image' && !isImageRecord(item)) return false;
      if (media === 'video' && isImageRecord(item)) return false;
      return true;
    });
  }, [items, view, media]);

  const mediaRef = useRef(media);
  useEffect(() => {
    if (tab !== 'video' || !items.length) return;
    const changed = mediaRef.current !== media;
    mediaRef.current = media;
    const queryId = new URLSearchParams(window.location.search).get('video');
    const linked = queryId ? filtered.find((item) => item.id === queryId) : undefined;
    if (linked && selected?.id !== linked.id) {
      void select(linked);
      return;
    }
    if (selected && filtered.some((item) => item.id === selected.id)) return;
    // 首次加载仍由 load() 按 URL 选中；只有切换类型后才改选中项。
    if (!changed) return;
    if (!filtered[0]) {
      setSelected(undefined);
      return;
    }
    void select(filtered[0]);
  }, [media, filtered, selected, tab, items.length]);

  async function select(item: VideoAsset) {
    const detail = await api<VideoAsset>(`/api/history/${item.id}`);
    setSelected(detail);
  }

  return (
    <main className="page-shell">
      <TopBar active="history" />
      <div className="page-heading">
        <div>
          <span className="eyebrow">HISTORY</span>
          <h1>历史任务</h1>
          <p>按时间查看通用解析、会议纪要与 Agent 平台转录任务。</p>
        </div>
      </div>
      <div className="history-filters">
        <div className="view-switch">
          {(['video', 'meeting', 'agent'] as const).map((id) => (
            <button type="button" key={id} className={tab === id ? 'active' : ''} onClick={() => setTab(id)}>
              {id === 'video' ? '通用解析' : id === 'meeting' ? '会议纪要' : 'Agent 平台'}
            </button>
          ))}
        </div>
        {tab === 'video' && (
          <>
            <input className="search-input" value={q} onChange={(e) => setQ(e.target.value)} placeholder="搜索标题、作者或平台" />            <AppSelect ariaLabel="平台筛选" value={platform} onChange={setPlatform} options={[{ value: '', label: '全部平台' }, ...platforms.map((item) => ({ value: item.id, label: item.name }))]} />
            <AppSelect ariaLabel="任务类型筛选" value={jobType} onChange={setJobType} options={[{ value: '', label: '全部任务类型' }, { value: 'download', label: '下载' }, { value: 'transcribe', label: '转录' }, { value: 'summarize', label: '总结' }]} />
            <AppSelect ariaLabel="状态筛选" value={status} onChange={setStatus} options={[{ value: '', label: '全部状态' }, { value: 'queued', label: '排队' }, { value: 'running', label: '进行中' }, { value: 'completed', label: '完成' }, { value: 'failed', label: '失败' }]} />
            <div className="media-switch" role="tablist" aria-label="解析记录类型">
              {([['all', '全部'], ['video', '视频'], ['image', '图片']] as const).map(([id, label]) => (
                <button type="button" key={id} className={media === id ? 'active' : ''} onClick={() => setMedia(id)}>{label}</button>
              ))}
            </div>
            <div className="view-switch">
              {(['all', 'video', 'summary'] as const).map((id) => (
                <button type="button" key={id} className={view === id ? 'active' : ''} onClick={() => setView(id)}>
                  {id === 'all' ? '全部进度' : id === 'video' ? '未总结' : '已总结'}
                </button>
              ))}
            </div>
            <button type="button" className="outline-button" onClick={() => load()}>筛选</button>
          </>
        )}
        {tab !== 'video' && (
          <input
            className="search-input"
            value={meetingQuery}
            onChange={(e) => setMeetingQuery(e.target.value)}
            placeholder="搜索标题、转录内容或纪要内容"
            aria-label={tab === 'agent' ? '搜索 Agent 转录' : '搜索会议'}
          />
        )}
        {tab !== 'video' && isAdmin && (
          <AppSelect
            ariaLabel="按用户筛选"
            value={ownerFilter}
            onChange={setOwnerFilter}
            options={[{ value: '', label: '全部用户' }, ...users.map((item) => ({ value: item.id, label: item.display_name || item.username }))]}
          />
        )}
      </div>
      <Toast message={toast} onClose={() => setToast('')} />
      <div className="history-layout">
        <section className="timeline">
          {tab === 'video' ? (
            <HistoryTimeline items={filtered} platforms={platforms} selectedId={selected?.id} deletingId={deletingId} onSelect={select} emptyText={media === 'image' ? '还没有图片解析记录' : media === 'video' ? '还没有视频解析记录' : undefined} />
          ) : (
            <MeetingHistoryList
              key={tab}
              items={meetings}
              selectedId={selectedMeeting?.id}
              onSelect={(item) => setSelectedMeeting(item)}
              emptyText={tab === 'agent' ? '还没有 Agent 平台转录记录' : undefined}
            />
          )}
        </section>
        <section className="history-detail">
          {tab === 'video' ? (
            <HistoryDetailPanel
              video={selected}
              platforms={platforms}
              templates={templates}
              deleting={deletingId === selected?.id}
              onRefresh={() => void load()}
              onRetry={async (jobId) => {
                try {
                  await api(`/api/jobs/${jobId}/retry`, { method: 'POST' });
                  setToast('已重新排队');
                  await load();
                } catch (error) {
                  setToast((error as Error).message);
                }
              }}
              onToast={(message) => setToast(message)}
              onDeleted={async (id) => {
                setDeletingId(id);
                try {
                  await api(`/api/videos/${id}`, { method: 'DELETE' });
                  setToast('已删除');
                  await load();
                } catch (error) {
                  setToast((error as Error).message);
                } finally {
                  setDeletingId(null);
                }
              }}
            />
          ) : (
            <MeetingHistoryDetail
              meetingId={selectedMeeting?.id}
              templates={templates}
              badge={tab === 'agent' ? 'Agent 平台' : '会议纪要'}
              defaultTab={tab === 'agent' ? 'transcript' : 'summary'}
              onToast={(message) => setToast(message)}
              onRenamed={(id, title) => {
                setMeetings((current) => current.map((item) => item.id === id ? { ...item, title } : item));
              }}
            />
          )}
        </section>
      </div>
    </main>
  );
}
