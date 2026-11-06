export type Platform = {
  id: string;
  name: string;
  short: string;
  logo: string | null;
  featured?: boolean;
};

export type MediaVariant = {
  id: string;
  format: string;
  quality?: string | null;
  media_type: string;
  download_status: string;
  file_size?: number | null;
};

export type Job = {
  id: string;
  video_id: string;
  job_type: string;
  status: string;
  progress: number;
  current_stage: string;
  input_media_type?: string | null;
  fallback_used?: boolean;
  error_code?: string | null;
  error_message?: string | null;
  created_at: string;
  started_at?: string | null;
  finished_at?: string | null;
  logs?: { at: string; level: string; message: string }[];
  progress_detail?: {
    stage?: string;
    message?: string;
    percent?: number;
    elapsed_seconds?: number;
    audio_seconds?: number | null;
    eta_seconds?: number | null;
    received_bytes?: number;
    total_bytes?: number;
  } | null;
};

export type Transcript = {
  id: string;
  model: string;
  language: string;
  text: string;
  segments: {
    start?: number;
    end?: number;
    start_ms?: number;
    end_ms?: number;
    text?: string;
    speaker?: string | null;
  }[];
  created_at?: string;
};

export type Summary = {
  id: string;
  provider: string;
  model: string;
  content_markdown: string;
  template_id?: string | null;
  created_at: string;
};

export type VideoAsset = {
  id: string;
  source_url: string;
  platform?: string | null;
  title: string;
  author?: string | null;
  thumbnail_url?: string | null;
  duration_seconds?: number | null;
  parse_status: string;
  created_at: string;
  last_processed_at?: string | null;
  has_transcript?: boolean;
  has_summary?: boolean;
  warning?: string;
  variants?: MediaVariant[];
  jobs?: Job[];
  transcripts?: Transcript[];
  summaries?: Summary[];
};

export type UploadResponse = {
  video: VideoAsset;
  duplicate: boolean;
};

export type MeetingSegment = {
  text?: string;
  start_ms?: number;
  end_ms?: number;
  speaker?: string | null;
  seq?: number;
  is_partial?: boolean;
};

export type MeetingRecord = {
  id: string;
  title: string;
  mode: 'live' | 'recording';
  status: string;
  language: string;
  audio_source: string;
  /** agent = Agent 平台发起；editable=false 时面板隐藏改名/重试/生成纪要（只读） */
  source?: 'agent' | 'web';
  editable?: boolean;
  video_id?: string | null;
  error_message?: string | null;
  live_segments?: MeetingSegment[];
  transcript?: Transcript | null;
  summary?: Summary | null;
  job?: Job | null;
  video?: VideoAsset | null;
  created_at: string;
  updated_at: string;
  ws_url?: string;
};

export type MeetingHistoryItem = {
  id: string;
  title: string;
  status: string;
  mode: 'live' | 'recording';
  language: string;
  // 来源：agent = Agent 平台（MCP/API）发起，web = 控制台录音/导入
  source?: 'agent' | 'web';
  // 归属人（admin 视角按用户筛选与展示）
  user_id?: string | null;
  user_name?: string | null;
  // 会议绑定的视频资产：结果面板（转录+纪要工作室）按它加载数据。
  video_id?: string | null;
  duration_seconds?: number | null;
  has_transcript: boolean;
  has_summary: boolean;
  // 列表悬停预览：转录/纪要开头摘录（无内容时为 null）。
  transcript_preview?: string | null;
  summary_preview?: string | null;
  error_message?: string | null;
  created_at: string;
  updated_at: string;
};

export type ApiKeyRecord = {
  id: string;
  name: string;
  prefix: string;
  masked: string;
  created_at: string;
  last_used_at?: string | null;
  key?: string;
  hint?: string;
};

export type Template = {
  id: string;
  name: string;
  description: string;
  origin: string;
  sections: { title: string; instruction: string; format?: string; item_format?: string }[];
  show_on_home?: boolean;
  is_default?: boolean;
  can_delete?: boolean;
};

// The subset of the "transcription" settings group that the summary panel needs
// so it can offer the model as a picker instead of linking to the settings page.
export type SummarySettings = {
  default_provider?: string;
  summary_model?: string;
  summary_model_path?: string;
  summary_model_found?: boolean;
  api_base_url?: string;
  api_key_masked?: string;
  default_language?: string;
};

