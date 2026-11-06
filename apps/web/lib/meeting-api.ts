import { API, api, uploadFileTo } from './api';
import { getAccessToken } from './auth';
import type { MeetingHistoryItem, MeetingRecord } from './types';

export function meetingWsUrl(meetingId: string) {
  const wsBase = API.replace(/^http/, 'ws');
  const token = getAccessToken();
  const query = token ? `?token=${encodeURIComponent(token)}` : '';
  return `${wsBase}/api/v1/meetings/${meetingId}/live${query}`;
}

export function listMeetings(q?: string, source?: 'agent' | 'web', userId?: string) {
  const params = new URLSearchParams();
  const keyword = q?.trim();
  if (keyword) params.set('q', keyword);
  // 历史任务子页：web = 控制台录音/导入，agent = Agent 平台发起的转写
  if (source) params.set('source', source);
  // admin 专用：按归属用户筛选
  if (userId) params.set('user_id', userId);
  const query = params.toString();
  return api<MeetingHistoryItem[]>(`/api/v1/meetings${query ? `?${query}` : ''}`);
}

export function createMeeting(body: { title?: string; mode: 'live' | 'recording'; language: string; audio_source: string; hotwords?: string }) {
  return api<MeetingRecord>('/api/v1/meetings', { method: 'POST', body: JSON.stringify(body) });
}

export function getMeeting(id: string) {
  return api<MeetingRecord>(`/api/v1/meetings/${id}`);
}

export function deleteMeeting(id: string) {
  return api<{ deleted: string }>(`/api/v1/meetings/${id}`, { method: 'DELETE' });
}

export function renameMeeting(id: string, title: string) {
  return api<MeetingRecord>(`/api/v1/meetings/${id}`, { method: 'PATCH', body: JSON.stringify({ title }) });
}

export function stopMeeting(id: string) {
  return api<MeetingRecord>(`/api/v1/meetings/${id}/stop`, { method: 'POST' });
}

export function retryTranscribe(id: string) {
  return api<MeetingRecord>(`/api/v1/meetings/${id}/retry-transcribe`, { method: 'POST' });
}

export function cancelJob(id: string) {
  return api<any>(`/api/jobs/${id}`, { method: 'DELETE' });
}

export function uploadMeetingAudio(
  id: string,
  file: File,
  transcribe = true,
  onProgress?: (percent: number) => void,
  signal?: AbortSignal,
) {
  return uploadFileTo<MeetingRecord>(
    `/api/v1/meetings/${id}/audio?transcribe=${transcribe ? 'true' : 'false'}`,
    file,
    onProgress,
    signal,
  );
}
