import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import FamilyLanguageAudit, { countLeftInLanguageHits } from './FamilyLanguageAudit';
import FamilyTimeline, { type TimelineEdit, type TimelineWord } from './FamilyTimeline';
import FamilyVoiceRefModal, { type VoiceRefSpan } from './FamilyVoiceRefModal';

interface FamilySessionSummary {
  session_id: string;
  label: string;
  duration_ms: number;
  word_count: number;
  finding_count: number;
  uncertain_count: number;
  effective_edit_count: number;
  mute_count: number;
  skip_count: number;
  restored_count: number;
  total_removed_ms: number;
  total_muted_ms: number;
  include_profanity: boolean;
  incomplete_categories: string[];
  revision_version: number;
  max_version: number;
  revision_sha256: string;
  can_undo: boolean;
  has_source_preview: boolean;
  available_tiers?: string[];
  disc_fingerprint?: string | null;
  content_hash?: string | null;
  title_index?: number | null;
  completed_at?: string | null;
  completed_destination?: string | null;
  archived?: boolean;
  default_skip_transition?: 'cut' | 'dip_to_black' | 'dissolve';
  default_skip_transition_ms?: number;
  surround_mute_mode?: 'front_lcr' | 'full_mix' | 'center_only';
}

interface FamilyQueueItem {
  job_id: string;
  fingerprint: string;
  media_id: string;
  display_title: string;
  title_index: number | null;
  state: 'waiting' | 'scanning' | 'ready' | 'failed' | 'skipped' | string;
  enabled: boolean;
  job_state: string;
  created_at: string;
  session_id: string | null;
  stage: string | null;
  progress_pct: number | null;
  started_at: string | null;
  updated_at: string | null;
  error: string | null;
  scan_mode?: 'guided_vision' | 'coarse_to_fine' | 'split_dialogue_vision' | 'balanced' | 'fast_vision' | 'thorough' | 'audio_only';
  scan_mode_source?: 'default' | 'disc' | 'video';
  video_scan_mode?: 'guided_vision' | 'coarse_to_fine' | 'split_dialogue_vision' | 'balanced' | 'fast_vision' | 'thorough' | 'audio_only' | null;
  disc_scan_mode?: 'guided_vision' | 'coarse_to_fine' | 'split_dialogue_vision' | 'balanced' | 'fast_vision' | 'thorough' | 'audio_only' | null;
  disc_item_count?: number;
  scene_hints?: string | null;
}

interface FamilyQueueWorkerStatus {
  automatic_family_scan: boolean;
  default_scan_mode?: 'guided_vision' | 'coarse_to_fine' | 'split_dialogue_vision' | 'balanced' | 'fast_vision' | 'thorough' | 'audio_only';
  catalogue_enabled?: boolean;
  advisory_search_enabled?: boolean;
  angelfin_enabled?: boolean;
  dtdd_enabled?: boolean;
  coarse_step_seconds?: number;
  automatic_processing_enabled: boolean;
  queue_paused: boolean;
  blocker: string | null;
}

interface ServerFamilyPlanItem {
  plan_id: string;
  disc_fingerprint: string;
  content_hash: string | null;
  title_index: number | null;
  state: string;
  independent_support: number;
  duration_ms: number;
  duration_delta_ms?: number | null;
  compatible?: boolean;
  effective_edit_count: number;
  decision_count: number;
  include_profanity: boolean;
  plan: Record<string, unknown>;
}

interface FindingItem {
  finding_id: string;
  category: 'sexual_dialogue' | 'profanity' | 'sexual_scene';
  modality?: 'video' | 'audio';
  tier: string | null;
  recommended_action: 'mute' | 'skip';
  start_ms: number;
  end_ms: number;
  uncertain: boolean;
  decision: 'restore' | 'mute' | 'skip' | 'disabled';
  effective_start_ms: number;
  effective_end_ms: number;
  effective_action: 'mute' | 'skip' | null;
  replacement_text?: string | null;
  voice_ref_spans?: VoiceRefSpan[];
  transition?: 'cut' | 'dip_to_black' | 'dissolve' | null;
  transition_ms?: number | null;
  flagged_text?: string | null;
  overridden: boolean;
  manual: boolean;
}

interface ReplacementSuggestion {
  word: string;
  syllables: number;
  estimated_ratio: number;
  fit: 'great' | 'tight' | 'stretch_risk';
  reason: string;
  source: 'dictionary' | 'local_llm';
}

interface ReplacementSuggestionPayload {
  flagged_text: string;
  before_text: string;
  after_text: string;
  duration_ms: number;
  original_syllables: number;
  inferred_role: string;
  suggestions: ReplacementSuggestion[];
}

function getModality(row: Pick<FindingItem, 'category' | 'modality'>): 'video' | 'audio' {
  return row.modality ?? (row.category === 'sexual_scene' ? 'video' : 'audio');
}

interface DiscoveredScan {
  bundle_id: string;
  label: string;
  duration_ms: number;
  word_count: number;
  aligned_word_count: number;
  audio_finding_count: number;
  video_finding_count: number;
  completed_categories: string[];
  missing_categories: string[];
  has_metadata: boolean;
  has_source_mkv: boolean;
  existing_session_id: string | null;
  existing_session_archived?: boolean;
  existing_session_completed_at?: string | null;
  has_updates_for_existing: boolean;
  update_summary: string[];
}

interface RenderProfileOption {
  profile_id: string;
  display_name: string;
  built_in: boolean;
  encoder: string;
  encoder_preset: string;
  rate_control?: 'quality' | 'vbr';
  effective_quality: number;
  effective_bitrate_kbps?: number;
  selective_decomb: boolean;
  nlmeans_preset: 'ultralight' | 'light' | 'medium' | 'strong' | null;
  nlmeans_tune: 'none' | 'film' | 'grain' | 'highmotion' | 'animation' | 'tape' | 'sprite';
  audio_primary_layout: string;
  audio_secondary_layout: string;
}

interface RenderOptions {
  source_height: number | null;
  source_resolution_tier: string;
  source_field_order: string | null;
  is_dvd_or_interlaced: boolean;
  handbrake_available: boolean;
  default_handbrake_profile_id: string;
  recommended_pipeline: 'single_pass_ffmpeg' | 'two_pass_handbrake';
  jellyfin_movie_available: boolean;
  jellyfin_tv_available: boolean;
  jellyfin_movie_folder_name: string | null;
  jellyfin_tv_folder_name: string | null;
  default_destination_mode: 'jellyfin' | 'custom';
  suggested_media_kind?: 'movie' | 'tv';
  suggested_title: string;
  suggested_year: string;
  suggested_edition: string;
  suggested_season?: number | null;
  suggested_episode_id?: string | null;
  matched_existing_folder?: string | null;
  profiles: RenderProfileOption[];
}

type NlmeansChoice = 'none' | 'ultralight' | 'light' | 'medium' | 'strong';
type NlmeansTuneChoice = 'none' | 'film' | 'grain' | 'highmotion' | 'animation' | 'tape' | 'sprite';

interface RenderStatusState {
  status: string;
  error: string | null;
  stage?: string | null;
  progress_pct?: number | null;
  fps?: number | null;
  speed?: number | null;
  eta_seconds?: number | null;
  destination_relative?: string | null;
  started_at?: string | null;
  updated_at?: string | null;
  finished_at?: string | null;
}

function formatEta(seconds: number | null | undefined): string | null {
  if (typeof seconds !== 'number' || !Number.isFinite(seconds) || seconds < 0) return null;
  const totalSec = Math.round(seconds);
  const hours = Math.floor(totalSec / 3600);
  const mins = Math.floor((totalSec % 3600) / 60);
  const secs = totalSec % 60;
  if (hours > 0) {
    return `${hours}:${String(mins).padStart(2, '0')}:${String(secs).padStart(2, '0')}`;
  }
  return `${String(mins).padStart(2, '0')}:${String(secs).padStart(2, '0')}`;
}

function formatElapsed(startedAt: string | null | undefined, nowMs: number): string | null {
  if (!startedAt) return null;
  const startMs = Date.parse(startedAt);
  if (!Number.isFinite(startMs)) return null;
  const totalSec = Math.max(0, Math.floor((nowMs - startMs) / 1000));
  const hours = Math.floor(totalSec / 3600);
  const mins = Math.floor((totalSec % 3600) / 60);
  const secs = totalSec % 60;
  if (hours > 0) {
    return `${hours}:${String(mins).padStart(2, '0')}:${String(secs).padStart(2, '0')}`;
  }
  return `${String(mins).padStart(2, '0')}:${String(secs).padStart(2, '0')}`;
}

interface SessionDetail {
  session: FamilySessionSummary;
  words: TimelineWord[];
  findings: FindingItem[];
  effective_edits: TimelineEdit[];
}

const WINDOW_WORDS = 200;
const MAX_VIEW_MS = 45_000;
const MIN_VIEW_MS = 1_500;

function formatMs(ms: number): string {
  const clamped = Math.max(0, Math.round(ms));
  const hours = Math.floor(clamped / 3_600_000);
  const mins = Math.floor((clamped % 3_600_000) / 60_000);
  const secs = Math.floor((clamped % 60_000) / 1000);
  const rem = clamped % 1000;
  return `${String(hours).padStart(2, '0')}:${String(mins).padStart(2, '0')}:${String(secs).padStart(2, '0')}.${String(rem).padStart(3, '0')}`;
}

function parseTimeInput(value: string): number | null {
  const clean = value.trim();
  if (!clean) return null;
  const parts = clean.split(':').map((p) => Number(p));
  if (parts.some((n) => !Number.isFinite(n) || n < 0)) return null;
  if (parts.length === 1) return Math.round(parts[0] * 1000);
  if (parts.length === 2) return Math.round((parts[0] * 60 + parts[1]) * 1000);
  if (parts.length === 3) return Math.round((parts[0] * 3600 + parts[1] * 60 + parts[2]) * 1000);
  return null;
}

type SkipTransition = 'cut' | 'dip_to_black' | 'dissolve';

const TRANSITION_LABELS: Record<SkipTransition, string> = {
  cut: 'Hard Cut',
  dip_to_black: 'Dip to Black',
  dissolve: 'Dissolve',
};

function formatTransitionBadge(mode: SkipTransition, ms: number | null | undefined): string {
  if (mode === 'cut') return 'Hard Cut';
  const sec = ((ms ?? 500) / 1000).toFixed(1);
  return `${mode === 'dip_to_black' ? 'Dip' : 'Dissolve'} ${sec}s`;
}

function keptSegmentsWithOverlap(
  startMs: number,
  endMs: number,
  edits: TimelineEdit[],
  defaultTransition: SkipTransition = 'cut',
  defaultTransitionMs = 500,
): { segs: Array<[number, number]>; overlaps: number[] } {
  const skipEdits = edits
    .filter((e) => e.action === 'skip' && e.end_ms > startMs && e.start_ms < endMs)
    .sort((a, b) => a.start_ms - b.start_ms);
  const segs: Array<[number, number]> = [];
  let cursor = startMs;
  for (const skip of skipEdits) {
    const cs = Math.max(startMs, skip.start_ms);
    const ce = Math.min(endMs, skip.end_ms);
    if (cs > cursor) segs.push([cursor, cs]);
    cursor = Math.max(cursor, ce);
  }
  if (cursor < endMs) segs.push([cursor, endMs]);
  const overlaps: number[] = [];
  for (let i = 0; i < segs.length - 1; i += 1) {
    const gapStart = segs[i][1];
    const gapEnd = segs[i + 1][0];
    const matched = skipEdits.find((s) => s.start_ms <= gapStart && s.end_ms >= gapEnd);
    const mode = matched?.transition ?? defaultTransition;
    const reqMs = matched?.transition_ms ?? defaultTransitionMs;
    if (mode !== 'dissolve') {
      overlaps.push(0);
      continue;
    }
    const budget = Math.min(
      Math.floor((segs[i][1] - segs[i][0]) * 0.4),
      Math.floor((segs[i + 1][1] - segs[i + 1][0]) * 0.4),
    );
    const eff = Math.min(reqMs, budget);
    overlaps.push(eff >= 80 ? eff : 0);
  }
  return { segs, overlaps };
}

function clampWindow(start: number, end: number, duration: number): { start_ms: number; end_ms: number } {
  const span = Math.max(MIN_VIEW_MS, Math.min(MAX_VIEW_MS, duration, end - start));
  const clampedStart = Math.max(0, Math.min(duration - span, Math.round(start)));
  return { start_ms: clampedStart, end_ms: Math.min(duration, Math.round(clampedStart + span)) };
}

function windowAround(startMs: number, endMs: number, durationMs: number): { start_ms: number; end_ms: number } {
  const pad = Math.max(4000, Math.round((endMs - startMs) * 1.2));
  return clampWindow(startMs - pad, endMs + pad, durationMs);
}

function FamilyEditorView() {
  const [sessions, setSessions] = useState<FamilySessionSummary[]>([]);
  const [activeId, setActiveId] = useState('');
  const [detail, setDetail] = useState<SessionDetail | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [statusNote, setStatusNote] = useState<string | null>(null);
  const [showOpen, setShowOpen] = useState(false);
  const [showManualOpen, setShowManualOpen] = useState(false);
  const [discoveredScans, setDiscoveredScans] = useState<DiscoveredScan[]>([]);
  const [discoverLoading, setDiscoverLoading] = useState(false);
  const [queueItems, setQueueItems] = useState<FamilyQueueItem[]>([]);
  const [queueWorker, setQueueWorker] = useState<FamilyQueueWorkerStatus | null>(null);
  const [showQueue, setShowQueue] = useState(false);
  const [queueHiddenByUser, setQueueHiddenByUser] = useState(false);
  const [queueBusyKey, setQueueBusyKey] = useState<string | null>(null);
  const [queueScopeByItem, setQueueScopeByItem] = useState<Record<string, 'video' | 'disc'>>({});
  const [hintsOpenByItem, setHintsOpenByItem] = useState<Record<string, boolean>>({});
  const [hintsDraftByItem, setHintsDraftByItem] = useState<Record<string, string>>({});
  const [replaceDraft, setReplaceDraft] = useState('');
  const [replaceCache, setReplaceCache] = useState<Record<string, ReplacementSuggestionPayload>>({});
  const [replaceBusy, setReplaceBusy] = useState(false);
  const [transitionMsDraft, setTransitionMsDraft] = useState('500');
  const [rightPaneTab, setRightPaneTab] = useState<'transcript' | 'language'>('transcript');
  const [transcribeState, setTranscribeState] = useState<{
    status: string;
    progress_pct?: number | null;
    stage?: string | null;
    error?: string | null;
    word_count?: number | null;
  } | null>(null);
  const [queueServerPlans, setQueueServerPlans] = useState<
    Record<string, { loading: boolean; checked: boolean; plans: ServerFamilyPlanItem[]; reason?: string | null }>
  >({});
  const selectionPlayEndRef = useRef<number | null>(null);
  const pendingSelectionPlayRef = useRef<{ startMs: number; endMs: number | null } | null>(null);
  const spacePlayModeRef = useRef<'selection' | 'playhead'>('selection');
  const lastNavIndexRef = useRef<number | null>(null);
  const filteredFindingsRef = useRef<FindingItem[]>([]);

  useEffect(() => {
    lastNavIndexRef.current = null;
    setSelectedFindingIds([]);
  }, [activeId]);

  const rememberIndexBeforeDelete = useCallback((findingId: string) => {
    const idx = filteredFindingsRef.current.findIndex((f) => f.finding_id === findingId);
    if (idx >= 0) {
      lastNavIndexRef.current = idx;
    }
  }, []);
  const [showMerge, setShowMerge] = useState(false);
  const [mergePath, setMergePath] = useState('');
  const [showRender, setShowRender] = useState(false);
  const [showPlans, setShowPlans] = useState(false);
  const [planFingerprint, setPlanFingerprint] = useState('');
  const [planBusy, setPlanBusy] = useState(false);
  const [planMessage, setPlanMessage] = useState<string | null>(null);
  const [serverPlans, setServerPlans] = useState<ServerFamilyPlanItem[]>([]);
  const [serverPlansReason, setServerPlansReason] = useState<string | null>(null);
  const [renderDest, setRenderDest] = useState('');
  const [destinationMode, setDestinationMode] = useState<'jellyfin' | 'custom'>('jellyfin');
  const [mediaKind, setMediaKind] = useState<'movie' | 'tv'>('movie');
  const [libraryTitle, setLibraryTitle] = useState('');
  const [libraryYear, setLibraryYear] = useState('');
  const [editionLabel, setEditionLabel] = useState('Family');
  const [seasonNumber, setSeasonNumber] = useState('1');
  const [episodeId, setEpisodeId] = useState('S01E01');
  const [renderOptions, setRenderOptions] = useState<RenderOptions | null>(null);
  const [selectedPreset, setSelectedPreset] = useState('__compatible__');
  const [pipelineMode, setPipelineMode] = useState<'single_pass_ffmpeg' | 'two_pass_handbrake'>('single_pass_ffmpeg');
  const [overrideDecomb, setOverrideDecomb] = useState(true);
  const [overrideNlmeans, setOverrideNlmeans] = useState<NlmeansChoice>('none');
  const [overrideNlmeansTune, setOverrideNlmeansTune] = useState<NlmeansTuneChoice>('none');
  const [allowIncomplete, setAllowIncomplete] = useState(false);
  const [renderThreads, setRenderThreads] = useState(0);
  const [renderState, setRenderState] = useState<RenderStatusState | null>(null);
  const [nowMs, setNowMs] = useState(() => Date.now());

  const [openLabel, setOpenLabel] = useState('');
  const [openWords, setOpenWords] = useState('');
  const [openEvidence, setOpenEvidence] = useState('');
  const [openMetadata, setOpenMetadata] = useState('');
  const [openSource, setOpenSource] = useState('');

  const [sortMode, setSortMode] = useState<'uncertain' | 'timeline'>('uncertain');
  const [filterMode, setFilterMode] = useState<'all' | 'video' | 'audio' | 'replaced' | 'uncertain' | 'profanity' | 'restored'>('all');

  const [activeFindingId, setActiveFindingId] = useState<string | null>(null);
  const [draftRange, setDraftRange] = useState<{ start_ms: number; end_ms: number } | null>(null);
  const [draftCategory, setDraftCategory] = useState<'sexual_dialogue' | 'profanity' | 'sexual_scene'>('sexual_dialogue');
  const [viewWindow, setViewWindow] = useState<{ start_ms: number; end_ms: number } | null>(null);
  const [previewMode, setPreviewMode] = useState<'original' | 'edited'>('edited');
  const [previewWindow, setPreviewWindow] = useState<{ start_ms: number; end_ms: number } | null>(null);
  const [previewLoadState, setPreviewLoadState] = useState<'idle' | 'loading' | 'ready' | 'error'>('idle');
  const [previewMeta, setPreviewMeta] = useState<{ audio_mode: string; detail: string } | null>(null);
  const activePreviewUrlRef = useRef<string | null>(null);
  const [peaks, setPeaks] = useState<number[]>([]);
  const [playheadMs, setPlayheadMs] = useState<number | null>(null);

  const [wordOffset, setWordOffset] = useState(0);
  const [wordSearch, setWordSearch] = useState('');
  const [jumpInput, setJumpInput] = useState('');
  const [selAnchor, setSelAnchor] = useState<number | null>(null);
  const [wordMenu, setWordMenu] = useState<{ word: TimelineWord; x: number; y: number } | null>(null);
  const [selectedFindingIds, setSelectedFindingIds] = useState<string[]>([]);
  const [voiceModalOpen, setVoiceModalOpen] = useState(false);

  const videoRef = useRef<HTMLVideoElement>(null);

  const loadSessions = async (selectId?: string) => {
    try {
      const res = await fetch('/family/sessions');
      if (!res.ok) throw new Error('Could not load Family review sessions.');
      const data = await res.json();
      const rows: FamilySessionSummary[] = data.sessions ?? [];
      setSessions(rows);
      const activeRows = rows.filter((r) => !r.archived);
      const nextId = selectId ?? (activeId || activeRows[0]?.session_id || '');
      if (nextId && rows.some((r) => r.session_id === nextId)) {
        setActiveId(nextId);
      } else {
        setActiveId('');
        setDetail(null);
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Could not load sessions.');
    }
  };

  const loadQueue = useCallback(async () => {
    try {
      const res = await fetch('/family/queue');
      if (!res.ok) return;
      const data = await res.json();
      setQueueItems(Array.isArray(data.items) ? data.items : []);
      setQueueWorker(data.worker ?? null);
    } catch {
      // Keep previous queue state on transient poll error.
    }
  }, []);

  const handleQueueAction = async (
    item: FamilyQueueItem,
    action: 'retry' | 'skip',
  ) => {
    const key = `${item.job_id}:${item.media_id}`;
    setQueueBusyKey(key);
    setError(null);
    setStatusNote(null);
    try {
      const res = await fetch(
        `/family/queue/${encodeURIComponent(item.job_id)}/${encodeURIComponent(item.media_id)}/${action}`,
        { method: 'POST' },
      );
      const payload = await res.json().catch(() => ({}));
      if (!res.ok) {
        throw new Error(
          typeof payload.detail === 'string'
            ? payload.detail
            : `Could not ${action} Family scan.`,
        );
      }
      setStatusNote(
        action === 'retry'
          ? `Re-queued ${item.display_title} for Family planning.`
          : `Skipped Family planning for ${item.display_title}; released to transcoding.`,
      );
      await loadQueue();
    } catch (err) {
      setError(err instanceof Error ? err.message : `Could not ${action} Family scan.`);
    } finally {
      setQueueBusyKey(null);
    }
  };

  const handleQueueScanModeChange = async (
    item: FamilyQueueItem,
    nextMode: '' | 'guided_vision' | 'coarse_to_fine' | 'split_dialogue_vision' | 'balanced' | 'fast_vision' | 'thorough' | 'audio_only',
    scope: 'video' | 'disc',
  ) => {
    const key = `${item.job_id}:${item.media_id}`;
    setQueueBusyKey(key);
    setError(null);
    setStatusNote(null);
    try {
      const res = await fetch(
        `/family/queue/${encodeURIComponent(item.job_id)}/${encodeURIComponent(item.media_id)}/scan-mode`,
        {
          method: 'PUT',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            scan_mode: nextMode || null,
            scope,
          }),
        },
      );
      const payload = await res.json().catch(() => ({}));
      if (!res.ok) {
        throw new Error(
          typeof payload.detail === 'string'
            ? payload.detail
            : 'Could not update scan mode.',
        );
      }
      const modeLabel = nextMode ? nextMode.replace('_', ' ') : 'default';
      setStatusNote(
        scope === 'disc'
          ? `Updated entire disc scan mode to ${modeLabel}.`
          : `Updated scan mode for ${item.display_title} to ${modeLabel}.`,
      );
      await loadQueue();
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Could not update scan mode.');
    } finally {
      setQueueBusyKey(null);
    }
  };

  const handleSaveQueueSceneHints = async (
    item: FamilyQueueItem,
    hintsText: string,
    customStatusNote?: string,
  ) => {
    const key = `${item.job_id}:${item.media_id}`;
    setQueueBusyKey(key);
    setError(null);
    setStatusNote(null);
    try {
      const res = await fetch(
        `/family/queue/${encodeURIComponent(item.job_id)}/${encodeURIComponent(item.media_id)}/scene-hints`,
        {
          method: 'PUT',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ scene_hints: hintsText.trim() || null }),
        },
      );
      const payload = await res.json().catch(() => ({}));
      if (!res.ok) {
        throw new Error(
          typeof payload.detail === 'string'
            ? payload.detail
            : 'Could not save scene hints.',
        );
      }
      setStatusNote(
        customStatusNote ??
          (hintsText.trim()
            ? `Saved offline scene hints for ${item.display_title}.`
            : `Cleared scene hints for ${item.display_title}.`),
      );
      setHintsDraftByItem((prev) => ({ ...prev, [key]: hintsText.trim() }));
      await loadQueue();
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Could not save scene hints.');
    } finally {
      setQueueBusyKey(null);
    }
  };

  const checkQueueItemServerPlans = useCallback(
    async (item: FamilyQueueItem, refresh = false) => {
      const key = `${item.job_id}:${item.media_id}`;
      setQueueServerPlans((prev) => ({
        ...prev,
        [key]: { loading: true, checked: prev[key]?.checked ?? false, plans: prev[key]?.plans ?? [] },
      }));
      try {
        const res = await fetch(
          `/family/queue/${encodeURIComponent(item.job_id)}/${encodeURIComponent(item.media_id)}/server-plans${refresh ? '?refresh=true' : ''}`,
        );
        const data = await res.json().catch(() => ({}));
        if (!res.ok || !data.supported) {
          setQueueServerPlans((prev) => ({
            ...prev,
            [key]: {
              loading: false,
              checked: true,
              plans: [],
              reason: typeof data.reason === 'string' ? data.reason : null,
            },
          }));
          return;
        }
        setQueueServerPlans((prev) => ({
          ...prev,
          [key]: {
            loading: false,
            checked: true,
            plans: Array.isArray(data.plans) ? data.plans : [],
            reason: null,
          },
        }));
      } catch {
        setQueueServerPlans((prev) => ({
          ...prev,
          [key]: { loading: false, checked: true, plans: [], reason: null },
        }));
      }
    },
    [],
  );

  useEffect(() => {
    if (!queueWorker?.catalogue_enabled) return;
    for (const item of queueItems) {
      if (item.state !== 'waiting' && item.state !== 'failed') continue;
      const key = `${item.job_id}:${item.media_id}`;
      if (queueServerPlans[key]?.loading || queueServerPlans[key]?.checked) continue;
      void checkQueueItemServerPlans(item, false);
    }
  }, [checkQueueItemServerPlans, queueItems, queueServerPlans, queueWorker?.catalogue_enabled]);

  const handleApplyQueueServerPlan = async (
    item: FamilyQueueItem,
    planItem: ServerFamilyPlanItem,
    runAudioTranscript: boolean,
  ) => {
    const key = `${item.job_id}:${item.media_id}`;
    setQueueBusyKey(key);
    setError(null);
    setStatusNote(null);
    try {
      const res = await fetch(
        `/family/queue/${encodeURIComponent(item.job_id)}/${encodeURIComponent(item.media_id)}/apply-server-plan`,
        {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            plan: planItem.plan,
            run_audio_transcript: runAudioTranscript,
          }),
        },
      );
      const payload = await res.json().catch(() => ({}));
      if (!res.ok) {
        throw new Error(typeof payload.detail === 'string' ? payload.detail : 'Could not apply server plan.');
      }
      const sid = String(payload.session_id);
      await loadSessions(sid);
      setActiveId(sid);
      if (payload.detail) setDetail(payload.detail);
      setShowOpen(false);
      await loadQueue();
      if (payload.transcribing) {
        setRightPaneTab('language');
        setTranscribeState({
          status: 'running',
          stage: 'Starting fast audio transcription…',
          progress_pct: 0,
        });
        setStatusNote(`Applied community plan ${planItem.plan_id} and started fast audio transcript.`);
      } else {
        setStatusNote(
          payload.transcribe_note
            ? `Applied community plan ${planItem.plan_id}. (${payload.transcribe_note})`
            : `Applied community plan ${planItem.plan_id} — ready to review.`,
        );
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Could not apply server plan.');
    } finally {
      setQueueBusyKey(null);
    }
  };

  const fetchTranscribeStatus = useCallback(async (sid: string) => {
    try {
      const res = await fetch(`/family/sessions/${encodeURIComponent(sid)}/transcribe-status`);
      if (!res.ok) return;
      const data = await res.json();
      setTranscribeState(data);
    } catch {
      // Retry next tick
    }
  }, []);

  useEffect(() => {
    if (!activeId) {
      setTranscribeState(null);
      return;
    }
    void fetchTranscribeStatus(activeId);
  }, [activeId, fetchTranscribeStatus]);

  const prevTranscribeStatusRef = useRef<string | null>(null);
  useEffect(() => {
    const prev = prevTranscribeStatusRef.current;
    const curr = transcribeState?.status ?? null;
    prevTranscribeStatusRef.current = curr;
    if (prev === 'running' && curr === 'completed' && activeId) {
      void fetch(`/family/sessions/${encodeURIComponent(activeId)}`)
        .then((res) => (res.ok ? res.json() : null))
        .then((data) => {
          if (data) setDetail(data);
        })
        .catch(() => undefined);
      setStatusNote(
        typeof transcribeState?.word_count === 'number'
          ? `Fast audio transcript ready (${transcribeState.word_count.toLocaleString()} words).`
          : 'Fast audio transcript ready.',
      );
    }
  }, [activeId, transcribeState?.status, transcribeState?.word_count]);

  useEffect(() => {
    if (!activeId || transcribeState?.status !== 'running') return;
    const timer = window.setInterval(() => {
      void fetchTranscribeStatus(activeId);
    }, 1500);
    return () => window.clearInterval(timer);
  }, [activeId, fetchTranscribeStatus, transcribeState?.status]);

  const handleStartAudioTranscribe = async () => {
    if (!activeId) return;
    setBusy(true);
    setError(null);
    try {
      const res = await fetch(`/family/sessions/${encodeURIComponent(activeId)}/transcribe-audio`, {
        method: 'POST',
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        throw new Error(typeof data.detail === 'string' ? data.detail : 'Could not start audio transcription.');
      }
      setTranscribeState(data);
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Could not start audio transcription.');
    } finally {
      setBusy(false);
    }
  };

  const handleFetchAngelFin = async (
    item: FamilyQueueItem,
    referenceText: string,
  ) => {
    const key = `${item.job_id}:${item.media_id}`;
    setQueueBusyKey(key);
    setError(null);
    setStatusNote(null);
    try {
      const trimmed = referenceText.trim();
      const bodyRef = trimmed && !trimmed.startsWith('{') && !trimmed.startsWith('[')
        ? trimmed
        : null;
      const res = await fetch(
        `/family/queue/${encodeURIComponent(item.job_id)}/${encodeURIComponent(item.media_id)}/fetch-angelfin`,
        {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ reference: bodyRef }),
        },
      );
      const payload = await res.json().catch(() => ({}));
      if (!res.ok) {
        throw new Error(
          typeof payload.detail === 'string'
            ? payload.detail
            : 'Could not fetch AngelFin filter.',
        );
      }
      if (typeof payload.scene_hints === 'string') {
        setHintsDraftByItem((prev) => ({ ...prev, [key]: payload.scene_hints }));
      }
      const title =
        typeof payload.title === 'string' && payload.title.trim()
          ? payload.title.trim()
          : item.display_title;
      const edition =
        typeof payload.edition_name === 'string' && payload.edition_name.trim()
          ? ` · ${payload.edition_name.trim()}`
          : '';
      const entryCount =
        typeof payload.total_entries === 'number' ? `${payload.total_entries} entries` : 'filter';
      const author =
        typeof payload.author === 'string' && payload.author.trim()
          ? ` by ${payload.author.trim()}`
          : '';
      const license =
        typeof payload.license === 'string' && payload.license.trim()
          ? ` (${payload.license.trim()})`
          : ' (CC-BY-4.0)';
      setStatusNote(
        `Fetched AngelFin ${entryCount} for ${title}${edition}${author}${license}.`,
      );
      await loadQueue();
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Could not fetch AngelFin filter.');
    } finally {
      setQueueBusyKey(null);
    }
  };

  const handleToggleArchive = async (session: FamilySessionSummary) => {
    const nextArchived = !session.archived;
    setBusy(true);
    setError(null);
    setStatusNote(null);
    try {
      const res = await fetch(
        `/family/sessions/${encodeURIComponent(session.session_id)}/archive`,
        {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ archived: nextArchived }),
        },
      );
      const payload = await res.json();
      if (!res.ok) {
        throw new Error(
          typeof payload.detail === 'string'
            ? payload.detail
            : 'Could not update review archive state.',
        );
      }
      setStatusNote(
        nextArchived
          ? `Moved ${session.label} to Completed Reviews.`
          : `Restored ${session.label} to Active Reviews.`,
      );
      await loadSessions(nextArchived ? '' : session.session_id);
      void loadDiscoveredScans();
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Could not update archive state.');
    } finally {
      setBusy(false);
    }
  };

  const loadDiscoveredScans = async () => {
    setDiscoverLoading(true);
    try {
      const res = await fetch('/family/discover');
      if (!res.ok) throw new Error('Could not scan for local Family scans.');
      const data = await res.json();
      setDiscoveredScans(Array.isArray(data.scans) ? data.scans : []);
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Could not scan for local Family scans.');
    } finally {
      setDiscoverLoading(false);
    }
  };

  const loadDetail = async (sessionId: string) => {
    if (!sessionId) {
      setDetail(null);
      return;
    }
    setBusy(true);
    setError(null);
    try {
      const res = await fetch(`/family/sessions/${encodeURIComponent(sessionId)}`);
      if (!res.ok) throw new Error('Could not load review details.');
      const data: SessionDetail = await res.json();
      setDetail(data);
      setPlanFingerprint(data.session.disc_fingerprint ?? '');
      setServerPlans([]);
      setServerPlansReason(null);
      setPlanMessage(null);
      const first = data.findings.find((f) => f.uncertain) ?? data.findings[0];
      if (first) {
        const win = windowAround(first.effective_start_ms, first.effective_end_ms, data.session.duration_ms);
        setActiveFindingId(first.finding_id);
        setDraftRange({ start_ms: first.effective_start_ms, end_ms: first.effective_end_ms });
        setViewWindow(win);
        setPreviewWindow(win);
        setPlayheadMs(first.effective_start_ms);
      } else {
        const win = clampWindow(0, Math.min(12_000, data.session.duration_ms), data.session.duration_ms);
        setActiveFindingId(null);
        setDraftRange({ start_ms: 0, end_ms: Math.min(2000, data.session.duration_ms) });
        setViewWindow(win);
        setPreviewWindow(win);
        setPlayheadMs(0);
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Could not load review details.');
    } finally {
      setBusy(false);
    }
  };

  useEffect(() => {
    void loadSessions();
    void loadDiscoveredScans();
    void loadQueue();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const hasActiveQueuePolling = queueItems.some(
    (item) => item.state === 'scanning' || item.state === 'waiting',
  );
  const hasScanningItem = queueItems.some((item) => item.state === 'scanning');

  useEffect(() => {
    if (!hasActiveQueuePolling && !showQueue) return;
    const timer = window.setInterval(() => {
      void loadQueue();
    }, 3000);
    return () => window.clearInterval(timer);
  }, [hasActiveQueuePolling, showQueue, loadQueue]);

  useEffect(() => {
    if (!hasScanningItem) return;
    const clock = window.setInterval(() => setNowMs(Date.now()), 1000);
    return () => window.clearInterval(clock);
  }, [hasScanningItem]);

  useEffect(() => {
    if (activeId) void loadDetail(activeId);
    else setDetail(null);
  }, [activeId]);

  const sessionId = detail?.session.session_id ?? null;
  const hasPreview = detail?.session.has_source_preview ?? false;
  const winStart = viewWindow?.start_ms ?? null;
  const winEnd = viewWindow?.end_ms ?? null;

  // Fetch waveform peaks whenever the visible timeline window changes.
  useEffect(() => {
    if (!sessionId || !hasPreview || winStart === null || winEnd === null) {
      setPeaks([]);
      return;
    }
    let cancelled = false;
    const timer = window.setTimeout(async () => {
      try {
        const url = `/family/sessions/${encodeURIComponent(sessionId)}/waveform?start_ms=${winStart}&end_ms=${winEnd}&bins=400`;
        const res = await fetch(url);
        if (!res.ok || cancelled) return;
        const data = await res.json();
        if (!cancelled) setPeaks(Array.isArray(data.peaks) ? data.peaks : []);
      } catch {
        if (!cancelled) setPeaks([]);
      }
    }, 150);
    return () => {
      cancelled = true;
      window.clearTimeout(timer);
    };
  }, [sessionId, hasPreview, winStart, winEnd]);

  // Debounce video preview reload so dragging handles stays silky-smooth.
  useEffect(() => {
    if (!viewWindow) return;
    const timer = window.setTimeout(() => setPreviewWindow(viewWindow), 320);
    return () => window.clearTimeout(timer);
  }, [viewWindow]);

  const applyRevision = useCallback(async (body: Record<string, unknown>, note?: string): Promise<SessionDetail | null> => {
    if (!activeId) return null;
    setBusy(true);
    setError(null);
    setStatusNote(null);
    try {
      const res = await fetch(`/family/sessions/${encodeURIComponent(activeId)}/revise`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
      });
      const payload = await res.json();
      if (!res.ok) throw new Error(typeof payload.detail === 'string' ? payload.detail : 'Edit failed.');
      setDetail(payload);
      setSessions((prev) => prev.map((row) => (row.session_id === payload.session.session_id ? payload.session : row)));
      if (Array.isArray(payload.findings)) {
        setActiveFindingId((prev) =>
          prev && payload.findings.some((row: FindingItem) => row.finding_id === prev) ? prev : null,
        );
      }
      const swallowedCount = typeof payload.swallowed_count === 'number' ? payload.swallowed_count : 0;
      const swallowSuffix =
        swallowedCount > 0
          ? ` (swallowed ${swallowedCount} encompassed flag${swallowedCount === 1 ? '' : 's'})`
          : '';
      if (note) setStatusNote(`${note}${swallowSuffix}`);
      else if (swallowSuffix) setStatusNote(`Updated${swallowSuffix}.`);
      return payload as SessionDetail;
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Edit failed.');
      return null;
    } finally {
      setBusy(false);
    }
  }, [activeId]);

  const handleMergeEvidence = async (event: React.FormEvent) => {
    event.preventDefault();
    if (!activeId || !mergePath.trim()) return;
    setBusy(true);
    setError(null);
    setStatusNote(null);
    try {
      const res = await fetch(`/family/sessions/${encodeURIComponent(activeId)}/merge-evidence`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ evidence_path: mergePath.trim() }),
      });
      const payload = await res.json();
      if (!res.ok) throw new Error(typeof payload.detail === 'string' ? payload.detail : 'Merge failed.');
      setDetail(payload);
      setSessions((prev) => prev.map((row) => (row.session_id === payload.session.session_id ? payload.session : row)));
      setShowMerge(false);
      setStatusNote(`Merged ${payload.added_findings ?? 0} finding(s) into v${payload.session.revision_version}.`);
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Merge failed.');
    } finally {
      setBusy(false);
    }
  };

  const loadRenderOptions = useCallback(async (sessionId: string) => {
    try {
      const res = await fetch(`/family/sessions/${encodeURIComponent(sessionId)}/render-options`);
      if (!res.ok) return;
      const data: RenderOptions = await res.json();
      setRenderOptions(data);
      setDestinationMode(data.default_destination_mode);
      if (data.suggested_media_kind === 'tv' && data.jellyfin_tv_available) {
        setMediaKind('tv');
      } else if (data.suggested_media_kind === 'movie' && data.jellyfin_movie_available) {
        setMediaKind('movie');
      }
      setLibraryTitle(data.suggested_title || '');
      setLibraryYear(data.suggested_year || '');
      setEditionLabel(data.suggested_edition || 'Family');
      if (typeof data.suggested_season === 'number' && data.suggested_season >= 1) {
        setSeasonNumber(String(data.suggested_season));
      }
      if (typeof data.suggested_episode_id === 'string' && data.suggested_episode_id.trim()) {
        setEpisodeId(data.suggested_episode_id.trim().toUpperCase());
      }
      const def = data.profiles.find((p) => p.profile_id === data.default_handbrake_profile_id) ?? data.profiles[0];
      if (def) {
        setSelectedPreset(def.profile_id);
        setPipelineMode(data.recommended_pipeline);
        setOverrideDecomb(def.selective_decomb);
        setOverrideNlmeans(def.nlmeans_preset ?? 'none');
        setOverrideNlmeansTune(def.nlmeans_tune);
      }
    } catch {
      // Keep standalone fallback presets available.
    }
  }, []);

  useEffect(() => {
    if (showRender && activeId) {
      void loadRenderOptions(activeId);
    }
  }, [showRender, activeId, loadRenderOptions]);

  const handleSelectPreset = (value: string) => {
    setSelectedPreset(value);
    if (!renderOptions || value === '__compatible__' || value === '__lossless__') return;
    const found = renderOptions.profiles.find((p) => p.profile_id === value);
    if (!found) return;
    setOverrideDecomb(found.selective_decomb);
    setOverrideNlmeans(found.nlmeans_preset ?? 'none');
    setOverrideNlmeansTune(found.nlmeans_tune);
    const needsHb = Boolean(found.nlmeans_preset) || renderOptions.is_dvd_or_interlaced;
    setPipelineMode(needsHb && renderOptions.handbrake_available ? 'two_pass_handbrake' : 'single_pass_ffmpeg');
  };

  const handleChangeNlmeans = (value: NlmeansChoice) => {
    setOverrideNlmeans(value);
    if (value === 'none') {
      setOverrideNlmeansTune('none');
      return;
    }
    if (overrideNlmeansTune === 'none') setOverrideNlmeansTune('film');
    if (renderOptions?.handbrake_available) setPipelineMode('two_pass_handbrake');
  };

  const handleStartRender = async (event: React.FormEvent) => {
    event.preventDefault();
    if (!detail) return;
    if (destinationMode === 'custom' && !renderDest.trim()) return;
    if (destinationMode === 'jellyfin' && !libraryTitle.trim()) return;
    setBusy(true);
    setError(null);
    const isStandalone = selectedPreset === '__compatible__' || selectedPreset === '__lossless__';
    const destFields =
      destinationMode === 'jellyfin'
        ? {
            destination_mode: 'jellyfin' as const,
            media_kind: mediaKind,
            library_title: libraryTitle.trim(),
            library_year: mediaKind === 'movie' ? libraryYear.trim() || null : null,
            edition_label: editionLabel.trim() || 'Family',
            season_number: mediaKind === 'tv' ? Number(seasonNumber) || 1 : null,
            episode_id: mediaKind === 'tv' ? episodeId.trim().toUpperCase() : null,
          }
        : {
            destination_mode: 'custom' as const,
            destination_path: renderDest.trim(),
          };
    const body = isStandalone
      ? {
          revision_sha256: detail.session.revision_sha256,
          ...destFields,
          render_mode: selectedPreset === '__lossless__' ? 'lossless' : 'compatible',
          profile: selectedPreset === '__lossless__' ? 'lossless' : 'compatible',
          render_threads: renderThreads,
          confirm_render: true,
          allow_incomplete: allowIncomplete,
        }
      : {
          revision_sha256: detail.session.revision_sha256,
          ...destFields,
          render_mode: pipelineMode,
          handbrake_profile_id: selectedPreset,
          selective_decomb: overrideDecomb,
          nlmeans_preset: overrideNlmeans,
          nlmeans_tune: overrideNlmeans === 'none' ? 'none' : overrideNlmeansTune,
          render_threads: renderThreads,
          confirm_render: true,
          allow_incomplete: allowIncomplete,
        };
    try {
      const res = await fetch(`/family/sessions/${encodeURIComponent(detail.session.session_id)}/render`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
      });
      const payload = await res.json();
      if (!res.ok) throw new Error(typeof payload.detail === 'string' ? payload.detail : 'Render failed to start.');
      setRenderState({
        status: payload.status,
        error: payload.error ?? null,
        stage: payload.stage ?? null,
        progress_pct: typeof payload.progress_pct === 'number' ? payload.progress_pct : 0,
        fps: typeof payload.fps === 'number' ? payload.fps : null,
        speed: typeof payload.speed === 'number' ? payload.speed : null,
        eta_seconds: typeof payload.eta_seconds === 'number' ? payload.eta_seconds : null,
        destination_relative: payload.destination_relative ?? null,
        started_at: payload.started_at ?? null,
        updated_at: payload.updated_at ?? null,
        finished_at: payload.finished_at ?? null,
      });
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Render failed to start.');
    } finally {
      setBusy(false);
    }
  };

  const fetchRenderStatus = useCallback(async (sessionId: string) => {
    try {
      const res = await fetch(`/family/sessions/${encodeURIComponent(sessionId)}/render-status`);
      if (!res.ok) return;
      const payload = await res.json();
      setRenderState({
        status: payload.status,
        error: payload.error ?? null,
        stage: payload.stage ?? null,
        progress_pct: typeof payload.progress_pct === 'number' ? payload.progress_pct : null,
        fps: typeof payload.fps === 'number' ? payload.fps : null,
        speed: typeof payload.speed === 'number' ? payload.speed : null,
        eta_seconds: typeof payload.eta_seconds === 'number' ? payload.eta_seconds : null,
        destination_relative: payload.destination_relative ?? null,
        started_at: payload.started_at ?? null,
        updated_at: payload.updated_at ?? null,
        finished_at: payload.finished_at ?? null,
      });
    } catch {
      // Retry on next tick
    }
  }, []);

  useEffect(() => {
    if (!activeId) {
      setRenderState(null);
      return;
    }
    void fetchRenderStatus(activeId);
  }, [activeId, fetchRenderStatus]);

  const prevRenderStatusRef = useRef<string | null>(null);
  useEffect(() => {
    const prev = prevRenderStatusRef.current;
    const curr = renderState?.status ?? null;
    prevRenderStatusRef.current = curr;
    if (prev === 'running' && curr === 'completed') {
      void loadSessions();
      void loadDiscoveredScans();
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [renderState?.status]);

  useEffect(() => {
    if (!activeId || renderState?.status !== 'running') return;
    const pollTimer = window.setInterval(() => {
      void fetchRenderStatus(activeId);
    }, 1500);
    const clockTimer = window.setInterval(() => {
      setNowMs(Date.now());
    }, 1000);
    return () => {
      window.clearInterval(pollTimer);
      window.clearInterval(clockTimer);
    };
  }, [activeId, renderState?.status, fetchRenderStatus]);

  const handleOpenSession = async (event: React.FormEvent) => {
    event.preventDefault();
    setBusy(true);
    setError(null);
    try {
      const res = await fetch('/family/sessions/open', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          label: openLabel,
          words_path: openWords,
          evidence_path: openEvidence,
          metadata_path: openMetadata.trim() || null,
          source_path: openSource.trim() || null,
        }),
      });
      const payload = await res.json();
      if (!res.ok) throw new Error(typeof payload.detail === 'string' ? payload.detail : 'Could not open scan.');
      setShowOpen(false);
      await loadSessions(payload.session_id);
      setActiveId(payload.session_id);
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Could not open scan.');
    } finally {
      setBusy(false);
    }
  };

  const handleOpenDiscovered = async (bundleId: string, mode: 'auto' | 'sync' | 'fresh') => {
    setBusy(true);
    setError(null);
    setStatusNote(null);
    try {
      const res = await fetch('/family/sessions/open-discovered', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ bundle_id: bundleId, mode }),
      });
      const payload = await res.json();
      if (!res.ok) throw new Error(typeof payload.detail === 'string' ? payload.detail : 'Could not open scan.');
      setShowOpen(false);
      await loadSessions(payload.session.session_id);
      setActiveId(payload.session.session_id);
      setDetail(payload);
      void loadDiscoveredScans();
      const updates: string[] = Array.isArray(payload.synced_updates) ? payload.synced_updates : [];
      setStatusNote(
        updates.length > 0
          ? `${payload.session.label}: ${updates.join(', ')}.`
          : `Opened ${payload.session.label} (already up to date).`,
      );
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Could not open scan.');
    } finally {
      setBusy(false);
    }
  };

  const renderSingleScanCard = (scan: DiscoveredScan) => (
    <div
      key={scan.bundle_id}
      className="p-3 rounded-lg border border-[var(--border-color)] bg-[var(--bg-tertiary)]/30 flex flex-wrap items-center justify-between gap-3 text-xs"
    >
      <div className="flex flex-col gap-1 min-w-[240px]">
        <div className="flex flex-wrap items-center gap-2">
          <span className="text-sm font-semibold text-white">{scan.label}</span>
          {scan.existing_session_archived && (
            <span className="px-1.5 py-0.5 rounded bg-emerald-500/20 border border-emerald-400/35 text-emerald-200 font-semibold">
              Completed
            </span>
          )}
        </div>
        <div className="flex flex-wrap items-center gap-1.5">
          <span className="font-mono text-[var(--text-muted)]">{formatMs(scan.duration_ms).slice(0, 8)}</span>
          <span className="px-1.5 py-0.5 rounded bg-sky-500/20 border border-sky-400/35 text-sky-200 font-semibold">Audio ({scan.audio_finding_count})</span>
          <span className="px-1.5 py-0.5 rounded bg-fuchsia-500/25 border border-fuchsia-400/40 text-fuchsia-200 font-semibold">Video ({scan.video_finding_count})</span>
          <span className="text-[var(--text-muted)]">Nyra {scan.aligned_word_count.toLocaleString()} / {scan.word_count.toLocaleString()} words</span>
          {scan.has_source_mkv ? (
            <span className="px-1.5 py-0.5 rounded bg-emerald-500/20 text-emerald-300">Video preview linked</span>
          ) : (
            <span className="px-1.5 py-0.5 rounded bg-amber-500/20 text-amber-300">No MKV linked</span>
          )}
        </div>
        {scan.has_updates_for_existing && scan.update_summary.length > 0 && (
          <span className="text-cyan-300">New since your last open: {scan.update_summary.join(' · ')}</span>
        )}
        {scan.missing_categories.length > 0 && (
          <span className="text-amber-300">Not scanned yet: {scan.missing_categories.join(', ')}</span>
        )}
      </div>
      <div className="flex items-center gap-2">
        {scan.existing_session_id && scan.has_updates_for_existing && (
          <button className="btn btn-primary text-xs" disabled={busy} onClick={() => void handleOpenDiscovered(scan.bundle_id, 'sync')}>
            Sync &amp; Open
          </button>
        )}
        {scan.existing_session_id && !scan.has_updates_for_existing && (
          <button className="btn btn-secondary text-xs" disabled={busy} onClick={() => void handleOpenDiscovered(scan.bundle_id, 'auto')}>
            {scan.existing_session_archived ? 'Re-open' : 'Open Existing'}
          </button>
        )}
        {scan.existing_session_id ? (
          <button className="btn btn-secondary text-xs" disabled={busy} onClick={() => void handleOpenDiscovered(scan.bundle_id, 'fresh')}>
            Open Fresh Copy
          </button>
        ) : (
          <button className="btn btn-primary text-xs" disabled={busy} onClick={() => void handleOpenDiscovered(scan.bundle_id, 'fresh')}>
            Open for Review
          </button>
        )}
      </div>
    </div>
  );

  const renderScanCards = () => {
    const activeScans = discoveredScans.filter((scan) => !scan.existing_session_archived);
    const completedScans = discoveredScans.filter((scan) => Boolean(scan.existing_session_archived));
    return (
      <div className="grid grid-cols-1 gap-2">
        {activeScans.length === 0 && (
          <div className="text-xs text-[var(--text-muted)] py-2">
            {discoverLoading
              ? 'Looking for saved Family scans…'
              : completedScans.length > 0
                ? 'No pending Family scans right now. Completed movies are tucked below.'
                : 'No saved Family scans found yet. Run a scan first, or use Advanced: Manual paths.'}
          </div>
        )}
        {activeScans.map(renderSingleScanCard)}
        {completedScans.length > 0 && (
          <details className="rounded-lg border border-[var(--border-color)] bg-[var(--bg-secondary)]/30 p-2">
            <summary className="cursor-pointer select-none text-xs font-medium text-[var(--text-muted)] hover:text-white">
              Completed Reviews ({completedScans.length})
            </summary>
            <div className="mt-2 grid grid-cols-1 gap-2">
              {completedScans.map(renderSingleScanCard)}
            </div>
          </details>
        )}
      </div>
    );
  };

  const activeQueueCount = queueItems.filter(
    (item) => item.state === 'scanning' || item.state === 'waiting' || item.state === 'failed',
  ).length;
  const shouldShowQueue = showQueue || (activeQueueCount > 0 && !queueHiddenByUser);

  const renderQueuePanel = () => {
    if (!shouldShowQueue) return null;
    const hasWaiting = queueItems.some((item) => item.state === 'waiting');
    return (
      <div className="p-3.5 rounded-xl bg-[var(--bg-secondary)]/75 border border-cyan-500/35 flex flex-col gap-2.5 flex-shrink-0 text-xs">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center gap-2">
            <span className="font-semibold text-white text-sm">Family Planning Queue</span>
            <span className="px-1.5 py-0.5 rounded bg-slate-700/80 text-slate-200 font-mono">
              {queueItems.length}
            </span>
            {hasActiveQueuePolling && (
              <span className="inline-flex items-center gap-1 px-2 py-0.5 rounded-full bg-sky-500/20 text-sky-200 text-[10px] font-semibold uppercase">
                <span className="h-1.5 w-1.5 rounded-full bg-sky-300 animate-pulse" />
                Live
              </span>
            )}
            {queueWorker?.dtdd_enabled && (
              <a
                href="https://www.doesthedogdie.com"
                target="_blank"
                rel="noopener noreferrer"
                className="text-[11px] text-amber-200 underline hover:text-white"
              >
                Powered by DoesTheDogDie.com
              </a>
            )}
            {queueWorker?.angelfin_enabled && (
              <a
                href="https://angelfin.media"
                target="_blank"
                rel="noopener noreferrer"
                className="text-[11px] text-indigo-300 underline hover:text-white"
              >
                Filters via AngelFin (CC-BY-4.0)
              </a>
            )}
          </div>
          <div className="flex items-center gap-2">
            <button
              type="button"
              className="btn btn-secondary text-xs py-1 px-2"
              onClick={() => void loadQueue()}
            >
              Refresh
            </button>
            <button
              type="button"
              className="btn btn-secondary text-xs py-1 px-2"
              onClick={() => {
                setShowQueue(false);
                setQueueHiddenByUser(true);
              }}
            >
              Hide
            </button>
          </div>
        </div>
        {hasWaiting && queueWorker && (queueWorker.queue_paused || !queueWorker.automatic_processing_enabled || queueWorker.blocker) && (
          <div className="p-2 rounded bg-amber-500/10 border border-amber-500/35 text-amber-100">
            {queueWorker.queue_paused
              ? 'Processing queue is paused — resume the queue to start waiting Family scans.'
              : !queueWorker.automatic_processing_enabled
                ? 'Automatic processing is turned off — enable it in Rip Pipeline to run waiting Family scans.'
                : `Waiting for analyzer: ${queueWorker.blocker}`}
          </div>
        )}
        {queueItems.length === 0 ? (
          <div className="text-[var(--text-muted)] py-1">
            No movies are in the Family planning queue yet.
          </div>
        ) : (
          <div className="grid grid-cols-1 gap-2 max-h-64 overflow-y-auto pr-1">
            {queueItems.map((item) => {
              const itemKey = `${item.job_id}:${item.media_id}`;
              const isBusyItem = queueBusyKey === itemKey;
              const pct = Math.min(100, Math.max(0, item.progress_pct ?? 0));
              const elapsed =
                item.state === 'scanning' ? formatElapsed(item.started_at, nowMs) : null;
              const badgeClass =
                item.state === 'scanning'
                  ? 'bg-sky-500/25 border-sky-400/50 text-sky-200'
                  : item.state === 'waiting'
                    ? 'bg-amber-500/20 border-amber-400/45 text-amber-200'
                    : item.state === 'ready'
                      ? 'bg-emerald-500/20 border-emerald-400/45 text-emerald-200'
                      : item.state === 'failed'
                        ? 'bg-red-500/20 border-red-400/45 text-red-200'
                        : 'bg-zinc-600/30 border-zinc-500/40 text-zinc-300';
              const badgeLabel =
                item.state === 'scanning'
                  ? 'Scanning'
                  : item.state === 'waiting'
                    ? item.enabled
                      ? 'Waiting'
                      : 'Paused (Off)'
                    : item.state === 'ready'
                      ? 'Ready for Review'
                      : item.state === 'failed'
                        ? 'Failed'
                        : 'Skipped';
              return (
                <div
                  key={itemKey}
                  className="p-2.5 rounded-lg border border-[var(--border-color)] bg-[var(--bg-tertiary)]/30 flex flex-col gap-1.5"
                >
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <div className="flex flex-wrap items-center gap-2 min-w-[200px]">
                      <span className="font-semibold text-white">{item.display_title}</span>
                      <span className={`px-1.5 py-0.5 rounded border text-[10px] font-semibold uppercase tracking-wide ${badgeClass}`}>
                        {badgeLabel}
                      </span>
                      <span className="font-mono text-[10px] text-[var(--text-muted)]">
                        {item.fingerprint.slice(0, 8)}
                        {item.title_index !== null ? ` · title ${item.title_index}` : ''}
                      </span>
                    </div>
                    <div className="flex items-center gap-2">
                      {elapsed && (
                        <span className="font-mono text-[var(--text-muted)]">
                          {elapsed}
                        </span>
                      )}
                      {item.state === 'scanning' && (
                        <span className="font-mono font-bold text-sky-200 tabular-nums">
                          {pct.toFixed(0)}%
                        </span>
                      )}
                      {item.state === 'ready' && item.session_id && (
                        <button
                          type="button"
                          className="btn btn-primary text-xs py-0.5 px-2"
                          onClick={() => {
                            setActiveId(item.session_id!);
                            setShowOpen(false);
                          }}
                        >
                          Open for Review
                        </button>
                      )}
                      {(item.state === 'waiting' || item.state === 'failed') && (
                        <button
                          type="button"
                          disabled={isBusyItem}
                          className="btn btn-secondary text-xs py-0.5 px-2"
                          onClick={() => void handleQueueAction(item, 'skip')}
                        >
                          Skip → Transcode
                        </button>
                      )}
                      {(item.state === 'failed' || item.state === 'skipped') && (
                        <button
                          type="button"
                          disabled={isBusyItem}
                          className="btn btn-secondary text-xs py-0.5 px-2"
                          onClick={() => void handleQueueAction(item, 'retry')}
                        >
                          Retry Scan
                        </button>
                      )}
                    </div>
                  </div>
                  {(item.state === 'waiting' || item.state === 'failed') && (() => {
                    const sp = queueServerPlans[itemKey];
                    const compat = (sp?.plans ?? []).filter((p) => p.compatible !== false);
                    if (!compat.length) return null;
                    const best = compat[0];
                    return (
                      <div className="rounded-lg border border-emerald-400/45 bg-emerald-500/10 px-2.5 py-2 flex flex-wrap items-center justify-between gap-2 text-[11px]">
                        <div className="text-emerald-100">
                          <span className="font-semibold">Community Family Plan found</span>{' '}
                          <span className="font-mono text-[10px] opacity-80">{best.plan_id}</span> · {best.state} ({best.independent_support} support) · {best.effective_edit_count} edits ({best.decision_count} decisions)
                        </div>
                        <div className="flex flex-wrap items-center gap-1.5">
                          <button
                            type="button"
                            disabled={isBusyItem}
                            className="px-2 py-0.5 rounded bg-emerald-500/90 hover:bg-emerald-400 text-slate-950 font-semibold disabled:opacity-40"
                            onClick={() => void handleApplyQueueServerPlan(item, best, true)}
                          >
                            Apply Plan + Fast Audio Transcript
                          </button>
                          <button
                            type="button"
                            disabled={isBusyItem}
                            className="px-2 py-0.5 rounded bg-[var(--bg-tertiary)] hover:bg-slate-600 text-white disabled:opacity-40"
                            onClick={() => void handleApplyQueueServerPlan(item, best, false)}
                          >
                            Apply Only (Instant)
                          </button>
                        </div>
                      </div>
                    );
                  })()}
                  {(item.state === 'waiting' || item.state === 'scanning' || item.state === 'failed') && (() => {
                    const selectedScope = queueScopeByItem[itemKey] ?? 'video';
                    const effectiveSource = item.scan_mode_source ?? 'default';
                    const sourceBadge =
                      effectiveSource === 'video'
                        ? 'This video'
                        : effectiveSource === 'disc'
                          ? 'Disc'
                          : 'Default';
                    const selectedValue =
                      selectedScope === 'disc'
                        ? (item.disc_scan_mode ?? '')
                        : (item.video_scan_mode ?? '');
                    const discCount = item.disc_item_count ?? 1;
                    return (
                      <div className="flex flex-wrap items-center gap-2 pt-0.5">
                        <span className="text-[11px] text-[var(--text-muted)]">Scan mode:</span>
                        <select
                          disabled={isBusyItem}
                          value={selectedValue}
                          onChange={(event) => {
                            const val = event.target.value as '' | 'guided_vision' | 'coarse_to_fine' | 'split_dialogue_vision' | 'balanced' | 'fast_vision' | 'thorough' | 'audio_only';
                            void handleQueueScanModeChange(item, val, selectedScope);
                          }}
                          className="rounded bg-[var(--bg-primary)] border border-[var(--border-color)] px-2 py-0.5 text-[11px] text-white"
                        >
                          <option value="">
                            {selectedScope === 'disc'
                              ? `Use default (${queueWorker?.default_scan_mode ?? 'balanced'})`
                              : `Inherit (${item.disc_scan_mode ?? queueWorker?.default_scan_mode ?? 'balanced'})`}
                          </option>
                          <option value="guided_vision">Guided Vision + Coarse Net</option>
                          <option value="coarse_to_fine">Coarse-to-Fine Local</option>
                          <option value="split_dialogue_vision">Split Dialogue + Vision (P100 8B best)</option>
                          <option value="balanced">Balanced (1 frame / 2s + dedup)</option>
                          <option value="fast_vision">Fast Vision (1 frame / 3s + dedup)</option>
                          <option value="thorough">Thorough (1 frame / 1s)</option>
                          <option value="audio_only">Audio &amp; Dialogue Only</option>
                        </select>
                        <div className="inline-flex rounded border border-[var(--border-color)] overflow-hidden text-[10px]">
                          <button
                            type="button"
                            className={`px-2 py-0.5 ${selectedScope === 'video' ? 'bg-cyan-500/30 text-cyan-100 font-semibold' : 'text-[var(--text-muted)] hover:text-white'}`}
                            onClick={() => setQueueScopeByItem((prev) => ({ ...prev, [itemKey]: 'video' }))}
                          >
                            This video
                          </button>
                          <button
                            type="button"
                            className={`px-2 py-0.5 border-l border-[var(--border-color)] ${selectedScope === 'disc' ? 'bg-cyan-500/30 text-cyan-100 font-semibold' : 'text-[var(--text-muted)] hover:text-white'}`}
                            onClick={() => setQueueScopeByItem((prev) => ({ ...prev, [itemKey]: 'disc' }))}
                          >
                            Entire disc{discCount > 1 ? ` (${discCount})` : ''}
                          </button>
                        </div>
                        <span className="px-1.5 py-0.5 rounded bg-slate-700/70 text-slate-200 text-[10px]">
                          {sourceBadge}: {item.scan_mode ?? queueWorker?.default_scan_mode ?? 'balanced'}
                        </span>
                        <button
                          type="button"
                          disabled={isBusyItem}
                          className={`px-2 py-0.5 rounded border text-[10px] ${
                            item.scene_hints
                              ? 'border-emerald-400/50 bg-emerald-500/15 text-emerald-200'
                              : 'border-[var(--border-color)] text-[var(--text-muted)] hover:text-white'
                          }`}
                          onClick={() => {
                            const nextOpen = !hintsOpenByItem[itemKey];
                            setHintsOpenByItem((prev) => ({ ...prev, [itemKey]: nextOpen }));
                            if (nextOpen && hintsDraftByItem[itemKey] === undefined) {
                              setHintsDraftByItem((prev) => ({
                                ...prev,
                                [itemKey]: item.scene_hints ?? '',
                              }));
                            }
                          }}
                        >
                          {item.scene_hints ? 'Scene hints ✓' : 'Scene hints'}
                        </button>
                        {item.state === 'scanning' && (
                          <span className="text-[10px] text-amber-200/80">
                            Applies if retried/restarted; finished vision chunks stay cached.
                          </span>
                        )}
                        {hintsOpenByItem[itemKey] && (
                          <div className="w-full pt-1 space-y-1.5">
                            <textarea
                              rows={3}
                              disabled={isBusyItem}
                              value={hintsDraftByItem[itemKey] ?? item.scene_hints ?? ''}
                              onChange={(event) =>
                                setHintsDraftByItem((prev) => ({
                                  ...prev,
                                  [itemKey]: event.target.value,
                                }))
                              }
                              placeholder="Parents Guide bullets, MM:SS-MM:SS ranges, flt_... ID, angelfin.media URL, or AngelFin filter JSON"
                              className="w-full rounded bg-[var(--bg-primary)] border border-[var(--border-color)] px-2 py-1 text-[11px] text-white"
                            />
                            <div className="flex flex-wrap items-center gap-2">
                              <button
                                type="button"
                                disabled={isBusyItem}
                                className="btn btn-primary text-[11px] py-0.5 px-2"
                                onClick={() =>
                                  void handleSaveQueueSceneHints(
                                    item,
                                    hintsDraftByItem[itemKey] ?? item.scene_hints ?? '',
                                  )
                                }
                              >
                                Save Hints
                              </button>
                              <button
                                type="button"
                                disabled={isBusyItem}
                                className="btn btn-secondary text-[11px] py-0.5 px-2"
                                onClick={() =>
                                  void handleFetchAngelFin(
                                    item,
                                    hintsDraftByItem[itemKey] ?? item.scene_hints ?? '',
                                  )
                                }
                              >
                                Fetch from AngelFin
                              </button>
                              <label className="btn btn-secondary text-[11px] py-0.5 px-2 cursor-pointer">
                                Import AngelFin JSON…
                                <input
                                  type="file"
                                  accept=".json,application/json"
                                  className="hidden"
                                  disabled={isBusyItem}
                                  onChange={(event) => {
                                    const file = event.target.files?.[0];
                                    event.target.value = '';
                                    if (!file) return;
                                    const reader = new FileReader();
                                    reader.onload = () => {
                                      const text = typeof reader.result === 'string' ? reader.result : '';
                                      if (!text.trim()) return;
                                      let summaryNote: string | undefined;
                                      try {
                                        const parsed = JSON.parse(text) as {
                                          entries?: unknown[];
                                          segments?: unknown[];
                                          work?: { title?: string };
                                        };
                                        const list = Array.isArray(parsed?.entries)
                                          ? parsed.entries
                                          : Array.isArray(parsed?.segments)
                                            ? parsed.segments
                                            : null;
                                        if (list) {
                                          const title =
                                            typeof parsed.work?.title === 'string' && parsed.work.title.trim()
                                              ? parsed.work.title.trim()
                                              : item.display_title;
                                          summaryNote = `Loaded AngelFin filter (${list.length} entries) for ${title}.`;
                                        }
                                      } catch {
                                        // Plain-text hints are saved as-is.
                                      }
                                      setHintsDraftByItem((prev) => ({
                                        ...prev,
                                        [itemKey]: text,
                                      }));
                                      void handleSaveQueueSceneHints(item, text, summaryNote);
                                    };
                                    reader.readAsText(file);
                                  }}
                                />
                              </label>
                              <a
                                href="https://angelfin.media"
                                target="_blank"
                                rel="noopener noreferrer"
                                className="text-[11px] text-indigo-300 underline hover:text-white"
                              >
                                Get filters at angelfin.media →
                              </a>
                              <button
                                type="button"
                                disabled={isBusyItem}
                                className="btn btn-secondary text-[11px] py-0.5 px-2"
                                onClick={() => void handleSaveQueueSceneHints(item, '')}
                              >
                                Clear
                              </button>
                            </div>
                          </div>
                        )}
                      </div>
                    );
                  })()}
                  {(item.state === 'scanning' || (item.state === 'failed' && item.error)) && (
                    <div className="flex flex-col gap-1">
                      <span className={item.state === 'failed' ? 'text-red-200' : 'text-sky-200'}>
                        {item.state === 'failed'
                          ? item.error
                          : item.stage || 'Scanning movie for Family edits…'}
                      </span>
                      {item.state === 'scanning' && (
                        <div className="w-full h-1.5 rounded-full bg-slate-800 overflow-hidden">
                          <div
                            className="h-full bg-gradient-to-r from-sky-400 to-cyan-300 transition-all duration-300"
                            style={{ width: `${pct}%` }}
                          />
                        </div>
                      )}
                    </div>
                  )}
                </div>
              );
            })}
          </div>
        )}
      </div>
    );
  };

  const activeUpdate = discoveredScans.find(
    (scan) => scan.existing_session_id === activeId && scan.has_updates_for_existing,
  );

  const focusRange = (startMs: number, endMs: number, fid: string | null) => {
    if (!detail) return;
    spacePlayModeRef.current = 'selection';
    selectionPlayEndRef.current = null;
    setSelectedFindingIds([]);
    setActiveFindingId(fid);
    setDraftRange({ start_ms: startMs, end_ms: Math.max(startMs + 20, endMs) });
    const win = windowAround(startMs, endMs, detail.session.duration_ms);
    setViewWindow(win);
    setPreviewWindow(win);
    setPlayheadMs(startMs);
    if (detail.words.length > 0) {
      const idx = detail.words.findIndex((w) => w.end_ms >= startMs);
      if (idx >= 0) setWordOffset(Math.max(0, idx - 30));
    }
  };

  const openWordMenu = useCallback((word: TimelineWord, clientX: number, clientY: number) => {
    const x = Math.min(Math.max(8, clientX), Math.max(8, window.innerWidth - 250));
    const y = Math.min(Math.max(8, clientY), Math.max(8, window.innerHeight - 210));
    setWordMenu({ word, x, y });
  }, []);

  useEffect(() => {
    if (!wordMenu) return;
    const onClose = () => setWordMenu(null);
    const onEsc = (event: KeyboardEvent) => {
      if (event.key === 'Escape') setWordMenu(null);
    };
    window.addEventListener('click', onClose);
    window.addEventListener('keydown', onEsc);
    return () => {
      window.removeEventListener('click', onClose);
      window.removeEventListener('keydown', onEsc);
    };
  }, [wordMenu]);

  const handleSelectWord = (word: TimelineWord, shiftKey: boolean) => {
    if (!detail) return;
    if (shiftKey && selAnchor !== null && detail.words[selAnchor]) {
      const lo = Math.min(selAnchor, word.index);
      const hi = Math.max(selAnchor, word.index);
      const first = detail.words[lo];
      const last = detail.words[hi];
      const next = { start_ms: first.start_ms, end_ms: Math.max(first.start_ms + 20, last.end_ms) };
      setActiveFindingId(null);
      spacePlayModeRef.current = 'selection';
      setDraftRange(next);
      setPlayheadMs(next.start_ms);
      if (!viewWindow || next.start_ms < viewWindow.start_ms || next.end_ms > viewWindow.end_ms) {
        setViewWindow(windowAround(next.start_ms, next.end_ms, detail.session.duration_ms));
      }
      return;
    }
    setSelAnchor(word.index);
    if (!viewWindow || word.start_ms < viewWindow.start_ms || word.start_ms > viewWindow.end_ms) {
      setViewWindow(windowAround(word.start_ms, Math.max(word.start_ms + 20, word.end_ms), detail.session.duration_ms));
    }
    handleSeek(word.start_ms);
  };

  const commitDraftAction = (
    action: 'mute' | 'skip' | 'restore',
    replacementText?: string | null,
    transitionOverride?: { mode?: SkipTransition | null; ms?: number | null },
    voiceRefSpansOverride?: VoiceRefSpan[],
  ) => {
    if (!draftRange) return;
    if (action === 'restore') {
      if (activeFindingId) {
        const fid = activeFindingId;
        rememberIndexBeforeDelete(fid);
        setActiveFindingId(null);
        void applyRevision({ op: 'override', finding_id: fid, decision: 'restore' }, 'Removed from timeline (Ctrl+Z to undo).');
      } else {
        void applyRevision(
          { op: 'restore_range', start_ms: draftRange.start_ms, end_ms: draftRange.end_ms },
          `Restored ${formatMs(draftRange.start_ms)}–${formatMs(draftRange.end_ms)}.`,
        );
      }
      return;
    }
    const cleanReplacement =
      action === 'mute' && typeof replacementText === 'string'
        ? replacementText.trim() || null
        : action === 'mute' && replacementText === null
          ? null
          : undefined;
    const hasTr = action === 'skip' && transitionOverride !== undefined;
    const trMode = hasTr ? (transitionOverride?.mode ?? null) : undefined;
    const trMs = hasTr && trMode !== 'cut' ? (transitionOverride?.ms ?? null) : null;
    if (activeFindingId) {
      const existingFinding = detail?.findings.find((f) => f.finding_id === activeFindingId);
      const payload: Record<string, unknown> = {
        op: 'override',
        finding_id: activeFindingId,
        decision: action,
        start_ms: draftRange.start_ms,
        end_ms: draftRange.end_ms,
      };
      if (cleanReplacement !== undefined) {
        payload.replacement_text = cleanReplacement;
        if (cleanReplacement) {
          payload.voice_ref_spans =
            voiceRefSpansOverride !== undefined
              ? voiceRefSpansOverride
              : (existingFinding?.voice_ref_spans ?? []);
        } else {
          payload.voice_ref_spans = [];
        }
      } else if (action === 'mute' && voiceRefSpansOverride !== undefined && existingFinding?.replacement_text) {
        payload.replacement_text = existingFinding.replacement_text;
        payload.voice_ref_spans = voiceRefSpansOverride;
      }
      if (hasTr) {
        payload.transition = trMode;
        payload.transition_ms = trMs;
      }
      const trNote = hasTr
        ? trMode
          ? `Set skip transition to ${formatTransitionBadge(trMode, trMs)}.`
          : 'Reset skip transition to default.'
        : null;
      const voiceNote =
        voiceRefSpansOverride !== undefined
          ? voiceRefSpansOverride.length > 0
            ? `Saved custom actor voice (${voiceRefSpansOverride.length} span${voiceRefSpansOverride.length === 1 ? '' : 's'}).`
            : 'Reset actor voice to Auto (±6s).'
          : null;
      void applyRevision(
        payload,
        voiceNote ??
          trNote ??
          (cleanReplacement
            ? `Set replacement "${cleanReplacement}" (${formatMs(draftRange.start_ms)}–${formatMs(draftRange.end_ms)}).`
            : `Updated to ${action.toUpperCase()} (${formatMs(draftRange.start_ms)}–${formatMs(draftRange.end_ms)}).`),
      );
      return;
    }
    const payload: Record<string, unknown> = {
      op: 'add_manual',
      category: draftCategory,
      action,
      start_ms: draftRange.start_ms,
      end_ms: draftRange.end_ms,
      uncertain: false,
    };
    if (cleanReplacement) {
      payload.replacement_text = cleanReplacement;
      if (voiceRefSpansOverride && voiceRefSpansOverride.length > 0) {
        payload.voice_ref_spans = voiceRefSpansOverride;
      }
    }
    if (hasTr && trMode) {
      payload.transition = trMode;
      payload.transition_ms = trMs;
    }
    const targetStart = draftRange.start_ms;
    const targetEnd = draftRange.end_ms;
    void applyRevision(
      payload,
      cleanReplacement
        ? `Added REPLACE "${cleanReplacement}" (${formatMs(targetStart)}–${formatMs(targetEnd)}).`
        : `Added ${action.toUpperCase()} (${formatMs(targetStart)}–${formatMs(targetEnd)}).`,
    ).then((updated) => {
      if (!updated || (!cleanReplacement && !hasTr)) return;
      const created = updated.findings.find(
        (row) =>
          row.finding_id.startsWith('manual-') &&
          row.effective_start_ms === targetStart &&
          row.effective_end_ms === targetEnd,
      );
      if (created) {
        setActiveFindingId(created.finding_id);
      }
    });
  };

  const fetchSuggestions = useCallback(
    async (sessionId: string, startMs: number, endMs: number, useLlm: boolean) => {
      const spanKey = `${sessionId}:${startMs}:${endMs}`;
      setReplaceBusy(true);
      try {
        const res = await fetch(
          `/family/sessions/${encodeURIComponent(sessionId)}/suggest-replacements`,
          {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ start_ms: startMs, end_ms: endMs, use_llm: useLlm }),
          },
        );
        if (!res.ok) return;
        const data = (await res.json()) as ReplacementSuggestionPayload;
        setReplaceCache((prev) => ({ ...prev, [spanKey]: data }));
      } finally {
        setReplaceBusy(false);
      }
    },
    [],
  );

  useEffect(() => {
    if (!activeId || !draftRange || !activeFindingId) return;
    const found = detail?.findings.find((f) => f.finding_id === activeFindingId) ?? null;
    if (found && getModality(found) !== 'audio') return;
    const spanKey = `${activeId}:${draftRange.start_ms}:${draftRange.end_ms}`;
    if (replaceCache[spanKey]) return;
    void fetchSuggestions(activeId, draftRange.start_ms, draftRange.end_ms, false);
  }, [activeId, activeFindingId, detail?.findings, draftRange, fetchSuggestions, replaceCache]);

  const handleAlignWindow = async () => {
    if (!activeId || !draftRange) return;
    setBusy(true);
    setError(null);
    setStatusNote('Running Nyra alignment for ±1 min around selection…');
    try {
      const res = await fetch(`/family/sessions/${encodeURIComponent(activeId)}/align-window`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          start_ms: draftRange.start_ms,
          end_ms: draftRange.end_ms,
          padding_ms: 60_000,
        }),
      });
      const payload = await res.json();
      if (!res.ok) throw new Error(typeof payload.detail === 'string' ? payload.detail : 'Nyra alignment failed.');
      setDetail(payload);
      setSessions((prev) => prev.map((row) => (row.session_id === payload.session.session_id ? payload.session : row)));
      const added = typeof payload.aligned_added === 'number' ? payload.aligned_added : 0;
      setStatusNote(`Nyra tightened +${added} words in ±1m window.`);
    } catch (err) {
      setStatusNote(null);
      setError(err instanceof Error ? err.message : 'Nyra alignment failed.');
    } finally {
      setBusy(false);
    }
  };

  const autoCommitActiveRange = useCallback(
    (startMs: number, endMs: number) => {
      if (!detail || !activeFindingId || busy) return;
      const found = detail.findings.find((f) => f.finding_id === activeFindingId);
      if (!found || (found.decision !== 'mute' && found.decision !== 'skip')) return;
      if (startMs === found.effective_start_ms && endMs === found.effective_end_ms) return;
      const payload: Record<string, unknown> = {
        op: 'override',
        finding_id: found.finding_id,
        decision: found.decision,
        start_ms: startMs,
        end_ms: endMs,
      };
      if (found.decision === 'mute' && found.replacement_text) {
        payload.replacement_text = found.replacement_text;
        payload.voice_ref_spans = found.voice_ref_spans ?? [];
      }
      if (found.decision === 'skip' && found.transition) {
        payload.transition = found.transition;
        payload.transition_ms = found.transition === 'cut' ? null : (found.transition_ms ?? null);
      }
      void applyRevision(
        payload,
        `Trimmed ${found.decision.toUpperCase()} (${formatMs(startMs)}–${formatMs(endMs)}).`,
      );
    },
    [activeFindingId, applyRevision, busy, detail],
  );

  const seekVideoToMovieMs = useCallback(
    (movieMs: number, targetMode: 'original' | 'edited' = previewMode) => {
      setPlayheadMs(movieMs);
      const video = videoRef.current;
      if (!video || !previewWindow || !detail) return;
      if (movieMs < previewWindow.start_ms || movieMs > previewWindow.end_ms) return;
      if (targetMode === 'original') {
        video.currentTime = (movieMs - previewWindow.start_ms) / 1000;
        return;
      }
      const { segs, overlaps } = keptSegmentsWithOverlap(
        previewWindow.start_ms,
        previewWindow.end_ms,
        detail.effective_edits,
        detail.session.default_skip_transition ?? 'cut',
        detail.session.default_skip_transition_ms ?? 500,
      );
      let elapsed = 0;
      for (let i = 0; i < segs.length; i += 1) {
        const [s, e] = segs[i];
        if (movieMs <= s) {
          video.currentTime = elapsed / 1000;
          return;
        }
        if (movieMs <= e) {
          video.currentTime = (elapsed + (movieMs - s)) / 1000;
          return;
        }
        elapsed += e - s - (overlaps[i] ?? 0);
      }
      video.currentTime = Math.max(0, elapsed) / 1000;
    },
    [detail, previewMode, previewWindow],
  );

  const handleSeek = useCallback(
    (movieMs: number) => {
      spacePlayModeRef.current = 'playhead';
      selectionPlayEndRef.current = null;
      seekVideoToMovieMs(movieMs);
    },
    [seekVideoToMovieMs],
  );

  const videoTimeToMovieMs = useCallback(
    (clipMs: number): number | null => {
      if (!previewWindow || !detail) return null;
      if (previewMode === 'original') {
        return Math.round(previewWindow.start_ms + clipMs);
      }
      const { segs, overlaps } = keptSegmentsWithOverlap(
        previewWindow.start_ms,
        previewWindow.end_ms,
        detail.effective_edits,
        detail.session.default_skip_transition ?? 'cut',
        detail.session.default_skip_transition_ms ?? 500,
      );
      let remaining = clipMs;
      for (let i = 0; i < segs.length; i += 1) {
        const [s, e] = segs[i];
        const len = e - s - (overlaps[i] ?? 0);
        if (remaining <= len) {
          return Math.round(s + remaining);
        }
        remaining -= len;
      }
      return previewWindow.end_ms;
    },
    [detail, previewMode, previewWindow],
  );

  const handleVideoTimeUpdate = () => {
    const video = videoRef.current;
    if (!video) return;
    const movieMs = videoTimeToMovieMs(video.currentTime * 1000);
    if (movieMs === null) return;
    setPlayheadMs(movieMs);
    if (selectionPlayEndRef.current !== null && movieMs >= selectionPlayEndRef.current) {
      selectionPlayEndRef.current = null;
      video.pause();
    }
  };

  const playSelectionRange = useCallback(
    (startMs: number, endMs: number) => {
      if (!detail) return;
      const found = activeFindingId
        ? detail.findings.find((f) => f.finding_id === activeFindingId) ?? null
        : null;
      const overlapsSkip =
        found?.decision === 'skip' ||
        detail.effective_edits.some(
          (edit) => edit.action === 'skip' && edit.end_ms > startMs && edit.start_ms < endMs,
        );
      const needsOriginal = previewMode === 'edited' && overlapsSkip;
      const needsNewWindow =
        !previewWindow || startMs < previewWindow.start_ms || endMs > previewWindow.end_ms;
      if (needsOriginal || needsNewWindow) {
        pendingSelectionPlayRef.current = { startMs, endMs };
        if (needsOriginal) setPreviewMode('original');
        if (needsNewWindow) {
          setPreviewWindow(windowAround(startMs, endMs, detail.session.duration_ms));
        }
        return;
      }
      const video = videoRef.current;
      if (!video) return;
      seekVideoToMovieMs(startMs);
      selectionPlayEndRef.current = endMs;
      void video.play().catch(() => {
        selectionPlayEndRef.current = null;
      });
    },
    [activeFindingId, detail, previewMode, previewWindow, seekVideoToMovieMs],
  );

  const playFromPlayhead = useCallback(
    (movieMs: number) => {
      if (!detail) return;
      selectionPlayEndRef.current = null;
      const needsNewWindow =
        !previewWindow || movieMs < previewWindow.start_ms || movieMs >= previewWindow.end_ms;
      if (needsNewWindow) {
        pendingSelectionPlayRef.current = { startMs: movieMs, endMs: null };
        setPreviewWindow(
          windowAround(
            movieMs,
            Math.min(detail.session.duration_ms, movieMs + 2000),
            detail.session.duration_ms,
          ),
        );
        return;
      }
      const video = videoRef.current;
      if (!video) return;
      seekVideoToMovieMs(movieMs);
      void video.play().catch(() => undefined);
    },
    [detail, previewWindow, seekVideoToMovieMs],
  );

  const consumePendingSelectionPlay = useCallback(() => {
    const pending = pendingSelectionPlayRef.current;
    const video = videoRef.current;
    if (!pending || !video || !previewWindow || !detail) return;
    if (
      pending.startMs < previewWindow.start_ms ||
      (pending.endMs !== null && pending.endMs > previewWindow.end_ms)
    ) {
      return;
    }
    pendingSelectionPlayRef.current = null;
    seekVideoToMovieMs(pending.startMs);
    selectionPlayEndRef.current = pending.endMs;
    void video.play().catch(() => {
      selectionPlayEndRef.current = null;
    });
  }, [detail, previewWindow, seekVideoToMovieMs]);

  useEffect(() => {
    let rafId = 0;
    const tick = () => {
      const endMs = selectionPlayEndRef.current;
      const video = videoRef.current;
      if (endMs !== null && video && !video.paused) {
        const movieMs = videoTimeToMovieMs(video.currentTime * 1000);
        if (movieMs !== null) {
          setPlayheadMs(movieMs);
          if (movieMs >= endMs) {
            selectionPlayEndRef.current = null;
            video.pause();
          }
        }
      }
      rafId = window.requestAnimationFrame(tick);
    };
    rafId = window.requestAnimationFrame(tick);
    return () => window.cancelAnimationFrame(rafId);
  }, [videoTimeToMovieMs]);

  const handleZoom = (factor: number) => {
    if (!detail || !viewWindow) return;
    const center = draftRange
      ? (draftRange.start_ms + draftRange.end_ms) / 2
      : (viewWindow.start_ms + viewWindow.end_ms) / 2;
    const half = Math.max(MIN_VIEW_MS / 2, Math.min(MAX_VIEW_MS / 2, ((viewWindow.end_ms - viewWindow.start_ms) * factor) / 2));
    setViewWindow(clampWindow(center - half, center + half, detail.session.duration_ms));
  };

  const handlePan = (deltaMs: number) => {
    if (!detail || !viewWindow) return;
    setViewWindow(clampWindow(viewWindow.start_ms + deltaMs, viewWindow.end_ms + deltaMs, detail.session.duration_ms));
  };

  const handleBatchIgnore = useCallback(
    (ids: string[]) => {
      if (!detail || ids.length === 0 || busy) return;
      const firstSlot = ids
        .map((id) => filteredFindingsRef.current.findIndex((f) => f.finding_id === id))
        .filter((idx) => idx >= 0)
        .sort((a, b) => a - b)[0];
      if (firstSlot !== undefined) {
        lastNavIndexRef.current = firstSlot;
      }
      setSelectedFindingIds([]);
      setActiveFindingId(null);
      void applyRevision(
        { op: 'batch_override', finding_ids: ids, decision: 'restore' },
        `Ignored ${ids.length} item${ids.length === 1 ? '' : 's'} (Ctrl+Z to undo).`,
      );
    },
    [applyRevision, busy, detail],
  );

  const handleGroupSelected = useCallback(
    (ids: string[], action: 'mute' | 'skip') => {
      if (!detail || ids.length === 0 || busy) return;
      setSelectedFindingIds([]);
      setActiveFindingId(null);
      void applyRevision(
        { op: 'group_findings', finding_ids: ids, action },
        `Grouped ${ids.length} item${ids.length === 1 ? '' : 's'} into 1 ${action.toUpperCase()} (Ctrl+Z to undo).`,
      ).then((updated) => {
        if (!updated) return;
        const created = updated.findings.find(
          (row) => row.finding_id.startsWith('manual-') && row.effective_action === action && !detail.findings.some((old) => old.finding_id === row.finding_id),
        );
        if (created) {
          spacePlayModeRef.current = 'selection';
          setActiveFindingId(created.finding_id);
          setDraftRange({ start_ms: created.effective_start_ms, end_ms: created.effective_end_ms });
          setPlayheadMs(created.effective_start_ms);
        }
      });
    },
    [applyRevision, busy, detail],
  );

  const handleMarqueeSelect = (startMs: number, endMs: number, findingIds: string[]) => {
    if (!detail) return;
    if (findingIds.length === 1) {
      const only = detail.findings.find((f) => f.finding_id === findingIds[0]);
      if (only) {
        focusRange(only.effective_start_ms, only.effective_end_ms, only.finding_id);
        return;
      }
    }
    if (findingIds.length > 1) {
      const matched = detail.findings.filter((f) => findingIds.includes(f.finding_id));
      const minStart = Math.min(...matched.map((f) => f.effective_start_ms));
      const maxEnd = Math.max(...matched.map((f) => f.effective_end_ms));
      spacePlayModeRef.current = 'selection';
      setActiveFindingId(null);
      setSelectedFindingIds(findingIds);
      setDraftRange({ start_ms: minStart, end_ms: Math.max(minStart + 20, maxEnd) });
      setPlayheadMs(minStart);
      return;
    }
    if (endMs - startMs >= 40) {
      spacePlayModeRef.current = 'selection';
      setSelectedFindingIds([]);
      setActiveFindingId(null);
      setDraftRange({ start_ms: startMs, end_ms: endMs });
      setPlayheadMs(startMs);
    }
  };

  // Keyboard shortcuts: Space play/pause, [ / ] set edges at playhead, Ctrl+Z undo.
  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      const tag = (event.target as HTMLElement | null)?.tagName;
      if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT') return;
      if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 'z') {
        event.preventDefault();
        if (detail?.session.can_undo && !busy) void applyRevision({ op: 'undo' }, 'Undid last edit.');
        return;
      }
      if (event.key === ' ') {
        const video = videoRef.current;
        if (!video && !draftRange) return;
        event.preventDefault();
        if (video && !video.paused) {
          selectionPlayEndRef.current = null;
          video.pause();
          return;
        }
        if (event.shiftKey && video) {
          selectionPlayEndRef.current = null;
          void video.play();
          return;
        }
        if (spacePlayModeRef.current === 'playhead' && playheadMs !== null) {
          playFromPlayhead(playheadMs);
          return;
        }
        if (draftRange) {
          playSelectionRange(draftRange.start_ms, draftRange.end_ms);
        }
        return;
      }
      if (event.key === 'Escape' && selectedFindingIds.length > 0) {
        setSelectedFindingIds([]);
        return;
      }
      if ((event.key === 'Delete' || event.key === 'Backspace') && selectedFindingIds.length > 0 && !busy) {
        event.preventDefault();
        handleBatchIgnore(selectedFindingIds);
        return;
      }
      if ((event.key === 'Delete' || event.key === 'Backspace') && activeFindingId && !busy) {
        const found = detail?.findings.find((f) => f.finding_id === activeFindingId);
        if (found && found.decision !== 'restore' && found.decision !== 'disabled') {
          event.preventDefault();
          const fid = activeFindingId;
          rememberIndexBeforeDelete(fid);
          setActiveFindingId(null);
          void applyRevision(
            { op: 'override', finding_id: fid, decision: 'restore' },
            'Removed from timeline (Ctrl+Z to undo).',
          );
          return;
        }
      }
      if (event.key === '[' && playheadMs !== null && draftRange) {
        event.preventDefault();
        const nextStart = Math.min(draftRange.end_ms - 20, playheadMs);
        setDraftRange({ start_ms: nextStart, end_ms: draftRange.end_ms });
        autoCommitActiveRange(nextStart, draftRange.end_ms);
      }
      if (event.key === ']' && playheadMs !== null && draftRange) {
        event.preventDefault();
        const nextEnd = Math.max(draftRange.start_ms + 20, playheadMs);
        setDraftRange({ start_ms: draftRange.start_ms, end_ms: nextEnd });
        autoCommitActiveRange(draftRange.start_ms, nextEnd);
      }
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [activeFindingId, applyRevision, autoCommitActiveRange, busy, detail?.findings, detail?.session.can_undo, draftRange, handleBatchIgnore, playFromPlayhead, playSelectionRange, playheadMs, rememberIndexBeforeDelete, selectedFindingIds]);

  const { videoCount, audioCount, replacedCount, ignoredCount, activeUncertainCount } = useMemo(() => {
    if (!detail) return { videoCount: 0, audioCount: 0, replacedCount: 0, ignoredCount: 0, activeUncertainCount: 0 };
    let video = 0;
    let audio = 0;
    let replaced = 0;
    let ignored = 0;
    let uncertain = 0;
    for (const row of detail.findings) {
      if (row.decision === 'disabled') continue;
      if (row.decision === 'restore') {
        ignored += 1;
        continue;
      }
      if (getModality(row) === 'video') video += 1;
      else audio += 1;
      if (row.decision === 'mute' && row.replacement_text) replaced += 1;
      if (row.uncertain) uncertain += 1;
    }
    return { videoCount: video, audioCount: audio, replacedCount: replaced, ignoredCount: ignored, activeUncertainCount: uncertain };
  }, [detail]);

  const swallowPreview = useMemo(() => {
    if (!detail || !draftRange) return { forSkip: 0, forMute: 0 };
    let forSkip = 0;
    let forMute = 0;
    for (const row of detail.findings) {
      if (row.finding_id === activeFindingId || row.decision === 'disabled' || row.decision === 'restore') continue;
      if (row.effective_start_ms >= draftRange.start_ms && row.effective_end_ms <= draftRange.end_ms) {
        forSkip += 1;
        if (row.decision !== 'skip') forMute += 1;
      }
    }
    return { forSkip, forMute };
  }, [detail, draftRange, activeFindingId]);

  const timelineFindings = useMemo(
    () =>
      (detail?.findings ?? []).map((row) => ({
        finding_id: row.finding_id,
        start_ms: row.effective_start_ms,
        end_ms: row.effective_end_ms,
        modality: getModality(row),
        decision: row.decision,
        uncertain: row.uncertain,
        replacement_text: row.replacement_text ?? null,
      })),
    [detail?.findings],
  );

  const filteredFindings = useMemo(() => {
    if (!detail) return [];
    const rows = detail.findings.filter((row) => {
      if (filterMode === 'restored') return row.decision === 'restore';
      if (row.decision === 'restore' || row.decision === 'disabled') return false;
      if (filterMode === 'video') return getModality(row) === 'video';
      if (filterMode === 'audio') return getModality(row) === 'audio';
      if (filterMode === 'replaced') return row.decision === 'mute' && Boolean(row.replacement_text);
      if (filterMode === 'uncertain') return row.uncertain;
      if (filterMode === 'profanity') return row.category === 'profanity';
      return true;
    });
    return [...rows].sort((a, b) => {
      if (sortMode === 'uncertain' && a.uncertain !== b.uncertain) return a.uncertain ? -1 : 1;
      return a.start_ms - b.start_ms;
    });
  }, [detail, filterMode, sortMode]);

  useEffect(() => {
    filteredFindingsRef.current = filteredFindings;
  }, [filteredFindings]);

  const navigateFinding = (direction: 'prev' | 'next' | 'next-uncertain') => {
    if (filteredFindings.length === 0) return;
    const currentIndex = filteredFindings.findIndex((f) => f.finding_id === activeFindingId);
    let target: FindingItem | undefined;
    if (currentIndex >= 0) {
      lastNavIndexRef.current = currentIndex;
      if (direction === 'prev') {
        target = filteredFindings[currentIndex === 0 ? filteredFindings.length - 1 : currentIndex - 1];
      } else if (direction === 'next') {
        target = filteredFindings[currentIndex >= filteredFindings.length - 1 ? 0 : currentIndex + 1];
      } else {
        const ordered = [
          ...filteredFindings.slice(currentIndex + 1),
          ...filteredFindings.slice(0, currentIndex + 1),
        ];
        target = ordered.find((f) => f.uncertain);
      }
    } else if (lastNavIndexRef.current !== null) {
      const slot = lastNavIndexRef.current;
      if (direction === 'prev') {
        target = filteredFindings[slot > 0 ? Math.min(slot - 1, filteredFindings.length - 1) : filteredFindings.length - 1];
      } else if (direction === 'next') {
        target = filteredFindings[slot < filteredFindings.length ? slot : 0];
      } else {
        const start = Math.min(Math.max(0, slot), filteredFindings.length);
        const ordered = [
          ...filteredFindings.slice(start),
          ...filteredFindings.slice(0, start),
        ];
        target = ordered.find((f) => f.uncertain);
      }
    } else if (direction === 'prev') {
      target = filteredFindings[filteredFindings.length - 1];
    } else if (direction === 'next') {
      target = filteredFindings[0];
    } else {
      target = filteredFindings.find((f) => f.uncertain);
    }
    if (target) {
      const nextIdx = filteredFindings.findIndex((f) => f.finding_id === target!.finding_id);
      if (nextIdx >= 0) lastNavIndexRef.current = nextIdx;
      focusRange(target.effective_start_ms, target.effective_end_ms, target.finding_id);
    }
  };

  const leftInLanguageCount = useMemo(
    () => (detail ? countLeftInLanguageHits(detail.words, detail.effective_edits) : 0),
    [detail],
  );

  const visibleWords = useMemo(() => {
    if (!detail) return [];
    const query = wordSearch.trim().toLowerCase();
    if (query) return detail.words.filter((w) => w.text.toLowerCase().includes(query)).slice(0, WINDOW_WORDS);
    return detail.words.slice(wordOffset, wordOffset + WINDOW_WORDS);
  }, [detail, wordOffset, wordSearch]);

  const wordStatus = (
    word: TimelineWord,
  ): { kind: 'skip' | 'mute' | 'replace'; replacementText?: string } | null => {
    if (!detail) return null;
    let state: { kind: 'skip' | 'mute' | 'replace'; replacementText?: string } | null = null;
    for (const edit of detail.effective_edits) {
      if (word.end_ms > edit.start_ms && word.start_ms < edit.end_ms) {
        if (edit.action === 'skip') return { kind: 'skip' };
        if (edit.replacement_text) {
          state = { kind: 'replace', replacementText: edit.replacement_text };
        } else if (state?.kind !== 'replace') {
          state = { kind: 'mute' };
        }
      }
    }
    return state;
  };

  const handleSurroundModeChange = async (nextMode: 'front_lcr' | 'full_mix' | 'center_only') => {
    try {
      const res = await fetch('/family/settings/surround-mode', {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ surround_mute_mode: nextMode }),
      });
      if (!res.ok) throw new Error('Could not update surround mute mode.');
      setDetail((prev) =>
        prev
          ? { ...prev, session: { ...prev.session, surround_mute_mode: nextMode } }
          : prev,
      );
      const label =
        nextMode === 'front_lcr'
          ? 'Front L+C+R'
          : nextMode === 'full_mix'
            ? 'All Non-LFE'
            : 'Center Only';
      setStatusNote(`Switched surround mute to ${label} — refreshing preview…`);
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Could not update surround mute mode.');
    }
  };

  const previewUrl =
    detail && detail.session.has_source_preview && previewWindow
      ? `/family/sessions/${encodeURIComponent(detail.session.session_id)}/preview?start_ms=${previewWindow.start_ms}&end_ms=${previewWindow.end_ms}&mode=${previewMode}&rev=${previewMode === 'edited' ? `${detail.session.revision_sha256.slice(0, 8)}-${detail.session.default_skip_transition ?? 'cut'}-${detail.session.default_skip_transition_ms ?? 500}-${detail.session.surround_mute_mode ?? 'front_lcr'}` : 'orig'}`
      : null;

  useEffect(() => {
    activePreviewUrlRef.current = previewUrl;
    if (!previewUrl) {
      setPreviewLoadState('idle');
      setPreviewMeta(null);
      return;
    }
    setPreviewLoadState('loading');
    setPreviewMeta(null);
  }, [previewUrl, previewMode]);

  const fetchPreviewMeta = useCallback(() => {
    if (previewMode !== 'edited' || !detail || !previewWindow || !previewUrl) return;
    const requestedUrl = previewUrl;
    const sessionId = detail.session.session_id;
    const { start_ms, end_ms } = previewWindow;
    void fetch(
      `/family/sessions/${encodeURIComponent(sessionId)}/preview-meta?start_ms=${start_ms}&end_ms=${end_ms}&mode=edited`,
    )
      .then((res) => (res.ok ? res.json() : null))
      .then((data) => {
        if (activePreviewUrlRef.current !== requestedUrl || !data) return;
        if (typeof data.audio_mode === 'string' && typeof data.detail === 'string') {
          setPreviewMeta({ audio_mode: data.audio_mode, detail: data.detail });
        }
      })
      .catch(() => undefined);
  }, [detail, previewMode, previewUrl, previewWindow]);

  const handleJump = () => {
    if (!detail) return;
    const ms = parseTimeInput(jumpInput);
    if (ms === null) return;
    setWordSearch('');
    focusRange(ms, Math.min(detail.session.duration_ms, ms + 2000), null);
  };

  const handleSavePlan = async (queueForServer: boolean) => {
    if (!detail) return;
    setPlanBusy(true);
    setPlanMessage(null);
    setError(null);
    try {
      const fp = planFingerprint.trim().toLowerCase();
      const res = await fetch(`/family/sessions/${encodeURIComponent(detail.session.session_id)}/record-plan`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          disc_fingerprint: fp || null,
          content_hash: detail.session.content_hash ?? null,
          title_index: detail.session.title_index ?? null,
          queue_for_server: queueForServer,
        }),
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || 'Could not save Family Plan.');
      const saved = data.plan;
      setPlanMessage(
        saved.state === 'pending'
          ? `Queued for RipWeaver server (${String(saved.payload_sha256).slice(0, 12)} · ${saved.effective_edit_count} edits).`
          : saved.state === 'sent'
            ? `Already uploaded to RipWeaver server (${String(saved.payload_sha256).slice(0, 12)}).`
            : `Saved locally (${String(saved.payload_sha256).slice(0, 12)} · ${saved.effective_edit_count} edits).`
      );
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Could not save Family Plan.');
    } finally {
      setPlanBusy(false);
    }
  };

  const handleCheckServerPlans = async () => {
    if (!detail) return;
    const fp = planFingerprint.trim().toLowerCase();
    if (!/^[0-9a-f]{16}$/.test(fp)) {
      setError('Enter a 16-character lowercase hex disc fingerprint first.');
      return;
    }
    setPlanBusy(true);
    setPlanMessage(null);
    setServerPlans([]);
    setServerPlansReason(null);
    setError(null);
    try {
      const qs = new URLSearchParams({
        disc_fingerprint: fp,
        duration_ms: String(detail.session.duration_ms),
      });
      if (detail.session.content_hash) qs.set('content_hash', detail.session.content_hash);
      if (typeof detail.session.title_index === 'number') qs.set('title_index', String(detail.session.title_index));
      const res = await fetch(`/family/plans/server?${qs.toString()}`);
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || 'Could not check RipWeaver server.');
      if (!data.supported) {
        setServerPlansReason(data.reason || 'Server Family Plan lookup is unavailable.');
        return;
      }
      const rows: ServerFamilyPlanItem[] = Array.isArray(data.plans) ? data.plans : [];
      setServerPlans(rows);
      if (rows.length === 0) {
        setServerPlansReason('No Family Plans found on the server for this disc fingerprint yet.');
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Could not check RipWeaver server.');
    } finally {
      setPlanBusy(false);
    }
  };

  const handleApplyServerPlan = async (item: ServerFamilyPlanItem) => {
    if (!detail) return;
    setPlanBusy(true);
    setError(null);
    setStatusNote(null);
    try {
      const res = await fetch(`/family/sessions/${encodeURIComponent(detail.session.session_id)}/apply-plan`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ plan: item.plan }),
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || 'Could not apply Family Plan.');
      setDetail(data);
      setStatusNote(`Applied server Family Plan ${item.plan_id} (${item.effective_edit_count} edits). Use Undo to revert.`);
      setPlanMessage(`Applied plan ${item.plan_id} as revision v${data.session.revision_version}.`);
      void loadSessions(detail.session.session_id);
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Could not apply Family Plan.');
    } finally {
      setPlanBusy(false);
    }
  };

  const activeSessions = useMemo(() => sessions.filter((s) => !s.archived), [sessions]);
  const completedSessions = useMemo(() => sessions.filter((s) => Boolean(s.archived)), [sessions]);

  const activeFinding = detail?.findings.find((f) => f.finding_id === activeFindingId) ?? null;
  const activeIsAudioEdit = activeFinding
    ? getModality(activeFinding) === 'audio'
    : draftCategory !== 'sexual_scene';
  const activeReplacementText =
    activeFinding?.replacement_text ??
    (draftRange
      ? detail?.effective_edits.find(
          (edit) =>
            edit.action === 'mute' &&
            Boolean(edit.replacement_text) &&
            edit.start_ms === draftRange.start_ms &&
            edit.end_ms === draftRange.end_ms,
        )?.replacement_text ?? null
      : null);
  const activeVoiceRefSpans: VoiceRefSpan[] =
    activeFinding?.voice_ref_spans ??
    (draftRange
      ? detail?.effective_edits.find(
          (edit) =>
            edit.action === 'mute' &&
            Boolean(edit.replacement_text) &&
            edit.start_ms === draftRange.start_ms &&
            edit.end_ms === draftRange.end_ms,
        )?.voice_ref_spans ?? []
      : []);
  const activeVoiceRefSec =
    activeVoiceRefSpans.reduce((acc, s) => acc + Math.max(0, s.end_ms - s.start_ms), 0) / 1000;
  const draftHasUnalignedWords = useMemo(
    () =>
      Boolean(
        detail &&
          draftRange &&
          detail.words.some(
            (w) =>
              !w.aligned &&
              w.end_ms > draftRange.start_ms &&
              w.start_ms < draftRange.end_ms,
          ),
      ),
    [detail, draftRange],
  );
  const replaceSpanKey = activeId && draftRange && activeIsAudioEdit
    ? `${activeId}:${draftRange.start_ms}:${draftRange.end_ms}`
    : null;
  const activeSuggestions = replaceSpanKey ? replaceCache[replaceSpanKey] ?? null : null;

  useEffect(() => {
    setReplaceDraft(activeReplacementText ?? '');
  }, [activeFinding?.finding_id, activeReplacementText]);

  const defaultSkipTransition: SkipTransition = detail?.session.default_skip_transition ?? 'cut';
  const defaultSkipTransitionMs = detail?.session.default_skip_transition_ms ?? 500;
  const activeIsSkipEdit = activeFinding
    ? activeFinding.decision === 'skip'
    : draftCategory === 'sexual_scene';
  const activeSkipTransition = activeFinding?.transition ?? null;
  const activeSkipTransitionMs = activeFinding?.transition_ms ?? null;
  const effectiveSkipMode: SkipTransition = activeSkipTransition ?? defaultSkipTransition;
  const effectiveSkipMs =
    effectiveSkipMode === 'cut'
      ? 0
      : (activeSkipTransitionMs ?? defaultSkipTransitionMs);

  useEffect(() => {
    setTransitionMsDraft(String(activeSkipTransitionMs ?? defaultSkipTransitionMs));
  }, [activeFinding?.finding_id, activeSkipTransitionMs, defaultSkipTransitionMs]);

  const adjacentShortClipMs = useMemo(() => {
    if (!detail || !draftRange || !activeIsSkipEdit || effectiveSkipMode === 'cut') return null;
    const skips = detail.effective_edits
      .filter((e) => e.action === 'skip')
      .sort((a, b) => a.start_ms - b.start_ms);
    let prevEnd = 0;
    let nextStart = detail.session.duration_ms;
    for (const s of skips) {
      if (s.end_ms <= draftRange.start_ms) prevEnd = Math.max(prevEnd, s.end_ms);
      else if (s.start_ms >= draftRange.end_ms) {
        nextStart = Math.min(nextStart, s.start_ms);
        break;
      }
    }
    const minSide = Math.min(draftRange.start_ms - prevEnd, nextStart - draftRange.end_ms);
    return minSide < Math.max(400, Math.round(effectiveSkipMs * 2.5)) ? Math.max(0, minSide) : null;
  }, [activeIsSkipEdit, detail, draftRange, effectiveSkipMode, effectiveSkipMs]);

  return (
    <div className="h-full flex flex-col gap-3 overflow-hidden">
      <div className="flex flex-wrap items-center justify-between gap-2 flex-shrink-0">
        <div>
          <h2 className="text-2xl font-bold heading-gradient">Family Review</h2>
          <p className="text-xs text-[var(--text-muted)]">
            Drag timeline edges to trim, preview Original vs Edited, and click Mute or Skip.
          </p>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <select
            className="input text-sm"
            value={activeId}
            onChange={(e) => setActiveId(e.target.value)}
            aria-label="Family review session"
          >
            <option value="">{activeSessions.length === 0 ? 'Select a review…' : 'Active reviews…'}</option>
            {activeSessions.length > 0 && (
              <optgroup label="Active Reviews">
                {activeSessions.map((s) => (
                  <option key={s.session_id} value={s.session_id}>
                    {s.label} (v{s.revision_version})
                  </option>
                ))}
              </optgroup>
            )}
            {completedSessions.length > 0 && (
              <optgroup label="Completed Reviews">
                {completedSessions.map((s) => (
                  <option key={s.session_id} value={s.session_id}>
                    ✓ {s.label} (v{s.revision_version})
                  </option>
                ))}
              </optgroup>
            )}
          </select>
          <button
            className={`btn text-sm inline-flex items-center gap-1.5 ${
              shouldShowQueue ? 'btn-primary' : 'btn-secondary'
            }`}
            onClick={() => {
              if (shouldShowQueue) {
                setShowQueue(false);
                setQueueHiddenByUser(true);
              } else {
                setShowQueue(true);
                setQueueHiddenByUser(false);
                void loadQueue();
              }
            }}
          >
            {hasActiveQueuePolling && (
              <span className="h-2 w-2 rounded-full bg-sky-300 animate-pulse" />
            )}
            Queue{queueItems.length > 0 ? ` (${queueItems.length})` : ''}
          </button>
          <button
            className="btn btn-secondary text-sm"
            onClick={() => {
              if (!showOpen) void loadDiscoveredScans();
              setShowOpen((v) => !v);
            }}
          >
            {showOpen ? 'Close Scans' : 'Open Scans…'}
          </button>
          {detail && (
            <>
              <button
                className="btn btn-secondary text-sm"
                onClick={() => {
                  setShowMerge((v) => !v);
                  setShowRender(false);
                  setShowPlans(false);
                }}
              >
                Merge Scan…
              </button>
              <button
                className="btn btn-secondary text-sm"
                onClick={() => {
                  setShowPlans((v) => !v);
                  setShowRender(false);
                  setShowMerge(false);
                }}
              >
                Server Plans…
              </button>
              <button
                className="btn btn-primary text-sm"
                onClick={() => {
                  setShowRender((v) => !v);
                  setShowMerge(false);
                  setShowPlans(false);
                }}
              >
                Approve &amp; Render…
              </button>
              <button
                className="btn btn-secondary text-sm"
                disabled={!detail.session.can_undo || busy}
                onClick={() => void applyRevision({ op: 'undo' }, 'Undid last edit.')}
              >
                Undo
              </button>
              <button
                className="btn btn-secondary text-sm"
                disabled={busy}
                onClick={() => void handleToggleArchive(detail.session)}
              >
                {detail.session.archived ? 'Restore' : 'Archive'}
              </button>
            </>
          )}
        </div>
      </div>

      {error && (
        <div className="p-2.5 rounded-lg bg-red-500/10 border border-red-500/30 text-xs text-red-200 flex-shrink-0">
          {error}
        </div>
      )}

      {renderQueuePanel()}

      {showPlans && detail && (
        <div className="p-4 rounded-xl bg-[var(--bg-secondary)]/70 border border-violet-500/30 flex flex-col gap-3 flex-shrink-0 text-xs">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div>
              <span className="font-semibold text-white text-sm">RipWeaver Server Family Plans</span>
              <p className="text-[var(--text-muted)]">
                Save or share your path-free edit choices (timecodes, categories, mute/skip/restore only) or apply a matching plan for the same disc fingerprint.
              </p>
            </div>
            <button type="button" className="btn btn-secondary text-xs" onClick={() => setShowPlans(false)}>Close</button>
          </div>
          <div className="flex flex-wrap items-end gap-2">
            <label className="flex flex-col gap-1">
              <span className="text-[var(--text-muted)]">Disc Fingerprint (16 hex chars)</span>
              <input
                type="text"
                className="input text-xs font-mono w-56"
                placeholder="0ad273bc15c36946"
                value={planFingerprint}
                onChange={(e) => setPlanFingerprint(e.target.value)}
              />
            </label>
            <button
              type="button"
              className="btn btn-secondary text-xs"
              disabled={planBusy}
              onClick={() => void handleSavePlan(false)}
            >
              Save Locally
            </button>
            <button
              type="button"
              className="btn btn-primary text-xs"
              disabled={planBusy}
              onClick={() => void handleSavePlan(true)}
            >
              Save &amp; Queue for Server
            </button>
            <button
              type="button"
              className="btn btn-secondary text-xs"
              disabled={planBusy}
              onClick={() => void handleCheckServerPlans()}
            >
              {planBusy ? 'Checking…' : 'Check RipWeaver Server'}
            </button>
          </div>
          {planMessage && (
            <div className="p-2 rounded bg-emerald-500/10 border border-emerald-500/30 text-emerald-200">
              {planMessage}
            </div>
          )}
          {serverPlansReason && (
            <div className="p-2 rounded bg-amber-500/10 border border-amber-500/30 text-amber-100">
              {serverPlansReason}
            </div>
          )}
          {serverPlans.length > 0 && (
            <div className="space-y-2">
              {serverPlans.map((item) => {
                const deltaMs = Math.abs(item.duration_ms - detail.session.duration_ms);
                const compatible = deltaMs <= 2000;
                return (
                  <div
                    key={item.plan_id}
                    className="flex flex-wrap items-center justify-between gap-2 p-2.5 rounded-lg border border-[var(--border-color)] bg-black/20"
                  >
                    <div className="space-y-0.5">
                      <div className="font-semibold text-white">
                        Plan <span className="font-mono">{item.plan_id}</span> · {item.state} ({item.independent_support} support)
                      </div>
                      <div className="text-[var(--text-muted)]">
                        {item.effective_edit_count} edits ({item.decision_count} decisions) · Profanity: {item.include_profanity ? 'on' : 'off'} · Δ duration: {(deltaMs / 1000).toFixed(2)}s
                      </div>
                    </div>
                    <button
                      type="button"
                      className="btn btn-primary text-xs"
                      disabled={planBusy || !compatible}
                      title={compatible ? 'Apply plan as a new reversible revision' : 'Duration differs by more than 2 seconds'}
                      onClick={() => void handleApplyServerPlan(item)}
                    >
                      {compatible ? 'Apply Plan' : 'Duration Mismatch'}
                    </button>
                  </div>
                );
              })}
            </div>
          )}
        </div>
      )}

      {renderState && renderState.status !== 'idle' && (() => {
        const rawPct =
          renderState.status === 'completed'
            ? 100
            : Math.min(100, Math.max(0, renderState.progress_pct ?? 0));
        const pctLabel =
          renderState.status === 'completed' ? '100%' : `${rawPct.toFixed(1)}%`;
        const elapsed =
          renderState.status === 'running'
            ? formatElapsed(renderState.started_at, nowMs)
            : null;
        return (
          <div
            className={`p-3 rounded-xl border text-xs flex flex-col gap-2 flex-shrink-0 ${
              renderState.status === 'completed'
                ? 'bg-emerald-500/10 border-emerald-500/40 text-emerald-100'
                : renderState.status === 'failed'
                  ? 'bg-red-500/10 border-red-500/40 text-red-100'
                  : 'bg-sky-500/10 border-sky-400/40 text-sky-100'
            }`}
          >
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="flex flex-wrap items-center gap-2">
                <span
                  className={`inline-flex items-center gap-1.5 px-2 py-0.5 rounded-full font-semibold uppercase tracking-wide text-[10px] ${
                    renderState.status === 'completed'
                      ? 'bg-emerald-500/25 text-emerald-200'
                      : renderState.status === 'failed'
                        ? 'bg-red-500/25 text-red-200'
                        : 'bg-sky-500/25 text-sky-200'
                  }`}
                >
                  {renderState.status === 'running' && (
                    <span className="h-1.5 w-1.5 rounded-full bg-sky-300 animate-pulse" />
                  )}
                  {renderState.status === 'completed'
                    ? 'Finished · 100%'
                    : renderState.status === 'failed'
                      ? 'Failed'
                      : 'Rendering'}
                </span>
                <span className="text-[var(--text-primary)]">
                  {renderState.status === 'running' &&
                    (renderState.stage || 'Rendering and verifying Family MKV in staging…')}
                  {renderState.status === 'completed' &&
                    (renderState.destination_relative
                      ? `Moved to Jellyfin: ${renderState.destination_relative}`
                      : 'Family MKV verified in staging.')}
                  {renderState.status === 'failed' &&
                    `Render stopped: ${renderState.error ?? 'Unknown error'}`}
                </span>
              </div>
              <div className="flex flex-wrap items-center gap-3">
                {renderState.status === 'running' && typeof renderState.fps === 'number' && (
                  <span className="font-mono text-sky-200 tabular-nums">{renderState.fps.toFixed(1)} fps</span>
                )}
                {renderState.status === 'running' && typeof renderState.speed === 'number' && (
                  <span className="font-mono text-cyan-200 tabular-nums">{renderState.speed.toFixed(2)}×</span>
                )}
                {renderState.status === 'running' && formatEta(renderState.eta_seconds) && (
                  <span className="font-mono text-emerald-200 tabular-nums">ETA {formatEta(renderState.eta_seconds)}</span>
                )}
                {elapsed && (
                  <span className="font-mono text-[var(--text-muted)]">Elapsed {elapsed}</span>
                )}
                <span className="font-mono text-base font-bold tabular-nums">
                  {pctLabel}
                </span>
                {renderState.status !== 'running' && (
                  <button
                    type="button"
                    className="btn btn-secondary text-[11px] py-0.5 px-2"
                    onClick={() => setRenderState(null)}
                  >
                    Dismiss
                  </button>
                )}
              </div>
            </div>
            <div
              className="w-full h-2.5 rounded-full bg-slate-800 overflow-hidden"
              role="progressbar"
              aria-valuenow={Math.round(rawPct)}
              aria-valuemin={0}
              aria-valuemax={100}
              aria-label="Family MKV render progress"
            >
              <div
                className={`h-full transition-all duration-300 ${
                  renderState.status === 'completed'
                    ? 'bg-emerald-400'
                    : renderState.status === 'failed'
                      ? 'bg-red-400'
                      : 'bg-gradient-to-r from-sky-400 to-cyan-300'
                }`}
                style={{ width: `${rawPct}%` }}
              />
            </div>
          </div>
        );
      })()}

      {showOpen && (
        <div className="p-4 rounded-xl bg-[var(--bg-secondary)]/70 border border-[var(--border-color)] flex flex-col gap-3 flex-shrink-0 max-h-[50vh] overflow-y-auto">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <span className="font-semibold text-white text-sm">Available Local Family Scans</span>
            <div className="flex items-center gap-2">
              <button className="btn btn-secondary text-xs" disabled={discoverLoading} onClick={() => void loadDiscoveredScans()}>
                {discoverLoading ? 'Scanning…' : 'Refresh'}
              </button>
              <button className="btn btn-secondary text-xs" onClick={() => setShowManualOpen((v) => !v)}>
                {showManualOpen ? 'Hide Manual Paths' : 'Advanced: Manual paths…'}
              </button>
            </div>
          </div>
          {renderScanCards()}
          {showManualOpen && (
        <form
          onSubmit={handleOpenSession}
          className="p-4 rounded-xl bg-[var(--bg-secondary)]/70 border border-[var(--border-color)] grid grid-cols-1 md:grid-cols-2 gap-3 flex-shrink-0"
        >
          <input className="input text-sm" placeholder="Label (e.g. Transformers 2007 Pilot)" value={openLabel} onChange={(e) => setOpenLabel(e.target.value)} required />
          <input className="input text-sm" placeholder="Word timeline JSON path (words.refined.json)" value={openWords} onChange={(e) => setOpenWords(e.target.value)} required />
          <input className="input text-sm" placeholder="Evidence JSON path (bonsai27b-dialogue-refined.json)" value={openEvidence} onChange={(e) => setOpenEvidence(e.target.value)} required />
          <input className="input text-sm" placeholder="Optional tier metadata JSON path (bonsai27b-adjudication.safe.json)" value={openMetadata} onChange={(e) => setOpenMetadata(e.target.value)} />
          <input className="input text-sm md:col-span-2" placeholder="Optional source MKV path for live waveform & clip preview" value={openSource} onChange={(e) => setOpenSource(e.target.value)} />
          <div className="md:col-span-2 flex justify-end gap-2">
            <button type="button" className="btn btn-secondary text-sm" onClick={() => setShowManualOpen(false)}>Cancel</button>
            <button type="submit" className="btn btn-primary text-sm" disabled={busy}>Open Session</button>
          </div>
        </form>
          )}
        </div>
      )}

      {activeUpdate && (
        <div className="p-2.5 rounded-lg bg-cyan-500/10 border border-cyan-400/40 text-xs text-cyan-100 flex flex-wrap items-center justify-between gap-2 flex-shrink-0">
          <span>New local scan data ready: {activeUpdate.update_summary.join(' · ')}</span>
          <button className="btn btn-primary text-xs" disabled={busy} onClick={() => void handleOpenDiscovered(activeUpdate.bundle_id, 'sync')}>
            Sync Latest Scans
          </button>
        </div>
      )}

      {showMerge && detail && (
        <form
          onSubmit={handleMergeEvidence}
          className="p-3 rounded-xl bg-[var(--bg-secondary)]/70 border border-[var(--border-color)] flex flex-wrap items-center gap-2 text-xs flex-shrink-0"
        >
          <span className="font-semibold text-white">Merge Evidence JSON:</span>
          <input
            className="input text-xs flex-1 min-w-[260px]"
            placeholder="Visual evidence JSON path (qwen8b-visual-evidence.json)"
            value={mergePath}
            onChange={(e) => setMergePath(e.target.value)}
            required
          />
          <button type="submit" className="btn btn-primary text-xs" disabled={busy}>Merge Findings</button>
          <button type="button" className="btn btn-secondary text-xs" onClick={() => setShowMerge(false)}>Cancel</button>
        </form>
      )}

      {showRender && detail && (() => {
        const isStandalone = selectedPreset === '__compatible__' || selectedPreset === '__lossless__';
        const activeProfile = !isStandalone
          ? renderOptions?.profiles.find((p) => p.profile_id === selectedPreset) ?? null
          : null;
        const nlmeansActive = overrideNlmeans !== 'none';
        const highDefTwoPass =
          !isStandalone &&
          pipelineMode === 'two_pass_handbrake' &&
          detail.session.skip_count > 0 &&
          (renderOptions?.source_height ?? 0) >= 720;
        return (
        <form
          onSubmit={handleStartRender}
          className="p-4 rounded-xl bg-[var(--bg-secondary)]/80 border border-emerald-500/40 flex flex-col gap-2.5 text-xs flex-shrink-0"
        >
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="flex flex-wrap items-center gap-2">
              <span className="font-semibold text-emerald-200 text-sm">
                Approve &amp; Build Family MKV — Rev v{detail.session.revision_version}
              </span>
              {renderOptions?.source_height && (
                <span className="px-2 py-0.5 rounded bg-slate-700/80 text-slate-200 font-mono">
                  {renderOptions.source_resolution_tier}
                  {renderOptions.is_dvd_or_interlaced ? ' DVD / interlaced' : ` ${renderOptions.source_field_order ?? 'progressive'}`}
                </span>
              )}
            </div>
            <span className="font-mono text-[var(--text-muted)]">SHA-256: {detail.session.revision_sha256.slice(0, 16)}…</span>
          </div>
          <div className="flex flex-wrap gap-4 text-[var(--text-muted)]">
            <span>Mutes: <strong className="text-amber-300">{detail.session.mute_count}</strong> ({(detail.session.total_muted_ms / 1000).toFixed(1)}s)</span>
            <span>Skips: <strong className="text-rose-300">{detail.session.skip_count}</strong> ({(detail.session.total_removed_ms / 1000).toFixed(1)}s)</span>
            {activeProfile && (
              <span>
                Output:{' '}
                <strong className="text-white">
                  {activeProfile.encoder} ·{' '}
                  {activeProfile.rate_control === 'vbr' && activeProfile.effective_bitrate_kbps
                    ? `VBR ${activeProfile.effective_bitrate_kbps} kbps`
                    : `Q${activeProfile.effective_quality}`}
                </strong>{' '}
                ({activeProfile.encoder_preset})
              </span>
            )}
            {isStandalone && (
              <span>Video: <strong className="text-white">{detail.session.skip_count > 0 ? (selectedPreset === '__lossless__' ? 'FFV1 lossless re-encode' : 'H.264 compatible re-encode') : 'Stream copy (no video re-encode)'}</strong></span>
            )}
          </div>
          <div className="flex flex-col gap-2 p-2.5 rounded-lg border border-[var(--border-color)] bg-[var(--bg-tertiary)]/30">
            <div className="flex flex-wrap items-center gap-2">
              <span className="text-[var(--text-muted)] font-medium">Destination:</span>
              <button
                type="button"
                disabled={!(renderOptions?.jellyfin_movie_available || renderOptions?.jellyfin_tv_available)}
                onClick={() => setDestinationMode('jellyfin')}
                className={`px-2.5 py-1 rounded border font-medium transition disabled:opacity-40 ${
                  destinationMode === 'jellyfin'
                    ? 'bg-emerald-500/25 border-emerald-400/60 text-emerald-200'
                    : 'bg-[var(--bg-secondary)] border-[var(--border-color)] text-[var(--text-muted)] hover:text-white'
                }`}
              >
                Move to Jellyfin (Default)
              </button>
              <button
                type="button"
                onClick={() => setDestinationMode('custom')}
                className={`px-2.5 py-1 rounded border font-medium transition ${
                  destinationMode === 'custom'
                    ? 'bg-sky-500/25 border-sky-400/60 text-sky-200'
                    : 'bg-[var(--bg-secondary)] border-[var(--border-color)] text-[var(--text-muted)] hover:text-white'
                }`}
              >
                Custom Staging Path
              </button>
            </div>
            {destinationMode === 'jellyfin' ? (
              <>
                <div className="grid grid-cols-1 md:grid-cols-6 gap-2">
                  <select
                    className="input text-xs"
                    value={mediaKind}
                    onChange={(e) => setMediaKind(e.target.value as 'movie' | 'tv')}
                  >
                    <option value="movie" disabled={renderOptions ? !renderOptions.jellyfin_movie_available : false}>Movie</option>
                    <option value="tv" disabled={renderOptions ? !renderOptions.jellyfin_tv_available : false}>TV Show</option>
                  </select>
                  <input
                    className="input text-xs md:col-span-2"
                    placeholder={mediaKind === 'movie' ? 'Movie title' : 'Series title'}
                    value={libraryTitle}
                    onChange={(e) => setLibraryTitle(e.target.value)}
                    required
                  />
                  {mediaKind === 'movie' ? (
                    <input
                      className="input text-xs"
                      placeholder="Year (2007)"
                      value={libraryYear}
                      onChange={(e) => setLibraryYear(e.target.value)}
                    />
                  ) : (
                    <>
                      <input
                        className="input text-xs"
                        type="number"
                        min={1}
                        max={99}
                        placeholder="Season"
                        value={seasonNumber}
                        onChange={(e) => setSeasonNumber(e.target.value)}
                        required
                      />
                      <input
                        className="input text-xs font-mono"
                        placeholder="S01E01"
                        value={episodeId}
                        onChange={(e) => setEpisodeId(e.target.value)}
                        required
                      />
                    </>
                  )}
                  <input
                    className={`input text-xs ${mediaKind === 'movie' ? 'md:col-span-2' : ''}`}
                    placeholder="Edition (Family 1080p)"
                    value={editionLabel}
                    onChange={(e) => setEditionLabel(e.target.value)}
                  />
                </div>
                {(() => {
                  const trimmedTitle = libraryTitle.trim();
                  const trimmedYear = libraryYear.trim();
                  const trimmedEdition = editionLabel.trim() || 'Family';
                  const suggestedKind = renderOptions?.suggested_media_kind ?? 'movie';
                  const matchesSuggested =
                    Boolean(renderOptions?.matched_existing_folder) &&
                    mediaKind === suggestedKind &&
                    trimmedTitle === (renderOptions?.suggested_title ?? '').trim() &&
                    (mediaKind === 'tv' || trimmedYear === (renderOptions?.suggested_year ?? '').trim());
                  const movieFolder = matchesSuggested
                    ? renderOptions!.matched_existing_folder!
                    : `${trimmedTitle || 'Title'}${trimmedYear ? ` (${trimmedYear})` : ''}`;
                  const tvFolder = matchesSuggested
                    ? renderOptions!.matched_existing_folder!
                    : trimmedTitle || 'Series';
                  const previewPath =
                    mediaKind === 'movie'
                      ? `${renderOptions?.jellyfin_movie_folder_name ?? 'Movies'}/${movieFolder}/${movieFolder} - ${trimmedEdition}.mkv`
                      : `${renderOptions?.jellyfin_tv_folder_name ?? 'TV Shows'}/${tvFolder}/Season ${String(Number(seasonNumber) || 1).padStart(2, '0')}/${tvFolder} - ${episodeId.trim().toUpperCase() || 'S01E01'} - ${trimmedEdition}.mkv`;
                  return (
                    <div className="text-[11px] text-[var(--text-muted)] flex flex-wrap items-center gap-1.5">
                      <span>Will render &amp; verify in staging, then move to:</span>
                      <span className="font-mono text-emerald-200">{previewPath}</span>
                      {matchesSuggested && (
                        <span className="px-1.5 py-0.5 rounded bg-emerald-500/20 border border-emerald-400/40 text-emerald-200 text-[10px] font-medium">
                          Matches existing Jellyfin folder
                        </span>
                      )}
                      <span>(never overwrites existing files; original stays untouched)</span>
                    </div>
                  );
                })()}
              </>
            ) : (
              <input
                className="input text-xs"
                placeholder="New output MKV path in a separate staging folder (e.g. G:\...\Family\Movie - Family.mkv)"
                value={renderDest}
                onChange={(e) => setRenderDest(e.target.value)}
                required
              />
            )}
          </div>
          <div className="flex flex-wrap items-center gap-2">
            <span className="text-[var(--text-muted)] font-medium">Encoding Preset:</span>
            <select
              className="input text-xs flex-1 min-w-[260px]"
              value={selectedPreset}
              onChange={(e) => handleSelectPreset(e.target.value)}
            >
              {renderOptions && renderOptions.profiles.length > 0 && (
                <optgroup label="RipWeaver HandBrake Profiles">
                  {renderOptions.profiles.map((prof) => (
                    <option key={prof.profile_id} value={prof.profile_id}>
                      {prof.display_name} ({prof.encoder},{' '}
                      {prof.rate_control === 'vbr' && prof.effective_bitrate_kbps
                        ? `VBR ${prof.effective_bitrate_kbps} kbps`
                        : `Q${prof.effective_quality}`}
                      )
                      {prof.profile_id === renderOptions.default_handbrake_profile_id ? ' — default' : ''}
                    </option>
                  ))}
                </optgroup>
              )}
              <optgroup label="Standalone FFmpeg">
                <option value="__compatible__">Compatible H.264 + FLAC</option>
                <option value="__lossless__">Lossless FFV1 + FLAC</option>
              </optgroup>
            </select>
            <span className="text-[var(--text-muted)] font-medium ml-1">CPU Threads:</span>
            <select
              className="input text-xs w-44"
              value={String(renderThreads)}
              onChange={(e) => setRenderThreads(Number(e.target.value))}
              aria-label="FFmpeg CPU Threads"
            >
              <option value="0">Auto (all cores — fastest)</option>
              <option value="2">2 threads (quiet)</option>
              <option value="4">4 threads (balanced)</option>
              <option value="8">8 threads (high)</option>
              <option value="12">12 threads (max)</option>
            </select>
          </div>
          {!isStandalone && activeProfile && (
            <div className="flex flex-col gap-2 p-2.5 rounded-lg border border-[var(--border-color)] bg-[var(--bg-tertiary)]/30">
              <div className="flex flex-wrap items-center gap-2">
                <span className="text-[var(--text-muted)] font-medium">Pipeline:</span>
                <button
                  type="button"
                  disabled={nlmeansActive}
                  title={nlmeansActive ? 'NLMeans grain cleanup requires 2-Pass via HandBrakeCLI' : undefined}
                  onClick={() => setPipelineMode('single_pass_ffmpeg')}
                  className={`px-2.5 py-1 rounded border font-medium transition disabled:opacity-40 ${
                    pipelineMode === 'single_pass_ffmpeg'
                      ? 'bg-emerald-500/25 border-emerald-400/60 text-emerald-200'
                      : 'bg-[var(--bg-secondary)] border-[var(--border-color)] text-[var(--text-muted)] hover:text-white'
                  }`}
                >
                  1-Pass Direct (Blu-ray / 4K)
                </button>
                <button
                  type="button"
                  disabled={!renderOptions?.handbrake_available}
                  title={!renderOptions?.handbrake_available ? 'HandBrakeCLI is not configured in RipWeaver' : undefined}
                  onClick={() => setPipelineMode('two_pass_handbrake')}
                  className={`px-2.5 py-1 rounded border font-medium transition disabled:opacity-40 ${
                    pipelineMode === 'two_pass_handbrake'
                      ? 'bg-sky-500/25 border-sky-400/60 text-sky-200'
                      : 'bg-[var(--bg-secondary)] border-[var(--border-color)] text-[var(--text-muted)] hover:text-white'
                  }`}
                >
                  2-Pass via HandBrakeCLI (DVDs · Decomb / NLMeans)
                </button>
              </div>
              <div className="flex flex-wrap items-center gap-3">
                <label className="flex items-center gap-1.5 cursor-pointer text-slate-200">
                  <input
                    type="checkbox"
                    checked={overrideDecomb}
                    onChange={(e) => setOverrideDecomb(e.target.checked)}
                  />
                  <span>Decomb</span>
                </label>
                <label className="flex items-center gap-1.5 text-slate-200">
                  <span>Denoise (NLMeans):</span>
                  <select
                    className="input text-xs py-0.5"
                    value={overrideNlmeans}
                    onChange={(e) => handleChangeNlmeans(e.target.value as NlmeansChoice)}
                  >
                    <option value="none">Off</option>
                    <option value="ultralight">Ultralight</option>
                    <option value="light">Light</option>
                    <option value="medium">Medium</option>
                    <option value="strong">Strong</option>
                  </select>
                </label>
                {nlmeansActive && (
                  <label className="flex items-center gap-1.5 text-slate-200">
                    <span>Tune:</span>
                    <select
                      className="input text-xs py-0.5"
                      value={overrideNlmeansTune}
                      onChange={(e) => setOverrideNlmeansTune(e.target.value as NlmeansTuneChoice)}
                    >
                      <option value="film">Film</option>
                      <option value="grain">Grain</option>
                      <option value="animation">Animation</option>
                      <option value="highmotion">High Motion</option>
                      <option value="tape">Tape</option>
                      <option value="sprite">Sprite</option>
                    </select>
                  </label>
                )}
              </div>
              <div className="text-[11px] text-[var(--text-muted)]">
                {pipelineMode === 'single_pass_ffmpeg'
                  ? `Cuts, mutes, and encodes ${activeProfile.encoder} (Q${activeProfile.effective_quality}) directly in one pass with no large temp file.`
                  : highDefTwoPass
                    ? 'Pass 1 writes a lossless FFV1 intermediate (~150–300 GB temp on HD/Blu-ray with cuts), Pass 2 runs HandBrakeCLI, then temp files are deleted.'
                    : 'Pass 1 applies lossless cuts/mutes, Pass 2 runs HandBrakeCLI with your selected filters, then temp files are deleted.'}
              </div>
            </div>
          )}
          {detail.session.incomplete_categories.length > 0 && (
            <label className="flex items-center gap-2 text-amber-200 bg-amber-500/10 border border-amber-500/30 rounded px-2.5 py-1.5 cursor-pointer">
              <input
                type="checkbox"
                checked={allowIncomplete}
                onChange={(e) => setAllowIncomplete(e.target.checked)}
              />
              <span>
                Missing categories: <strong>{detail.session.incomplete_categories.join(', ')}</strong>. I reviewed this revision and approve building without them.
              </span>
            </label>
          )}
          {renderState && renderState.status !== 'idle' && (() => {
            const rawPct =
              renderState.status === 'completed'
                ? 100
                : Math.min(100, Math.max(0, renderState.progress_pct ?? 0));
            const pctLabel =
              renderState.status === 'completed' ? '100%' : `${rawPct.toFixed(1)}%`;
            return (
              <div className={`px-2.5 py-2 rounded border flex flex-col gap-1.5 ${
                renderState.status === 'completed'
                  ? 'bg-emerald-500/15 border-emerald-500/40 text-emerald-200'
                  : renderState.status === 'failed'
                    ? 'bg-red-500/15 border-red-500/40 text-red-200'
                    : 'bg-sky-500/15 border-sky-500/40 text-sky-200'
              }`}>
                <div className="flex items-center justify-between gap-2">
                  <span>
                    {renderState.status === 'running' && (renderState.stage || 'Rendering and verifying Family MKV in staging… (original MKV stays untouched)')}
                    {renderState.status === 'completed' &&
                      (renderState.destination_relative
                        ? `Family MKV verified and moved to Jellyfin: ${renderState.destination_relative}`
                        : 'Family MKV passed stream and full-decode verification in staging!')}
                    {renderState.status === 'failed' && `Render stopped: ${renderState.error ?? 'Unknown error'}`}
                  </span>
                  <span className="flex items-center gap-2 font-mono tabular-nums">
                    {renderState.status === 'running' && typeof renderState.fps === 'number' && (
                      <span className="text-sky-200">{renderState.fps.toFixed(1)} fps</span>
                    )}
                    {renderState.status === 'running' && typeof renderState.speed === 'number' && (
                      <span className="text-cyan-200">{renderState.speed.toFixed(2)}×</span>
                    )}
                    {renderState.status === 'running' && formatEta(renderState.eta_seconds) && (
                      <span className="text-emerald-200">ETA {formatEta(renderState.eta_seconds)}</span>
                    )}
                    <span className="font-bold">{pctLabel}</span>
                  </span>
                </div>
                <div className="w-full h-1.5 rounded-full bg-slate-800 overflow-hidden">
                  <div
                    className={`h-full transition-all duration-300 ${
                      renderState.status === 'completed'
                        ? 'bg-emerald-400'
                        : renderState.status === 'failed'
                          ? 'bg-red-400'
                          : 'bg-sky-400'
                    }`}
                    style={{ width: `${rawPct}%` }}
                  />
                </div>
              </div>
            );
          })()}
          <div className="flex justify-end gap-2">
            <button type="button" className="btn btn-secondary text-xs" onClick={() => setShowRender(false)}>Close</button>
            <button
              type="submit"
              className="btn btn-primary text-xs"
              disabled={
                busy ||
                renderState?.status === 'running' ||
                !detail.session.has_source_preview ||
                (detail.session.incomplete_categories.length > 0 && !allowIncomplete) ||
                (!isStandalone && nlmeansActive && pipelineMode === 'single_pass_ffmpeg')
              }
            >
              {destinationMode === 'jellyfin' ? 'Approve & Render to Jellyfin' : 'Approve & Start Family Render'}
            </button>
          </div>
        </form>
        );
      })()}

      {!detail || !viewWindow || !draftRange ? (
        <div className="flex-1 flex flex-col gap-3 overflow-y-auto rounded-xl border border-[var(--border-color)] bg-[var(--bg-secondary)]/40 p-4 text-sm text-[var(--text-muted)]">
          {statusNote && (
            <div className="p-2 rounded bg-emerald-500/10 border border-emerald-500/30 text-xs text-emerald-200">
              {statusNote}
            </div>
          )}
          <span>
            {activeQueueCount > 0
              ? 'Movies in the Family Planning Queue above will appear here automatically once their scan finishes.'
              : 'Pick a saved Family scan to review AI edits on the draggable timeline.'}
          </span>
          {!showOpen && renderScanCards()}
        </div>
      ) : (
        <>
          <div className="flex flex-wrap items-center gap-3 px-3 py-2 rounded-xl bg-[var(--bg-secondary)]/60 border border-[var(--border-color)] text-xs flex-shrink-0">
            <span className="font-semibold text-white">v{detail.session.revision_version}</span>
            <span className="text-amber-300">{detail.session.mute_count} mutes ({(detail.session.total_muted_ms / 1000).toFixed(1)}s)</span>
            <span className="text-rose-300">{detail.session.skip_count} skips ({(detail.session.total_removed_ms / 1000).toFixed(1)}s)</span>
            <span className="text-sky-300">{activeUncertainCount} uncertain</span>
            <label className="flex items-center gap-1.5 cursor-pointer">
              <input
                type="checkbox"
                checked={detail.session.include_profanity}
                disabled={busy}
                onChange={(e) => void applyRevision({ op: 'set_profanity', include_profanity: e.target.checked })}
              />
              <span>Include profanity</span>
            </label>
            {(detail.session.available_tiers ?? []).map((tier) => (
              <div key={tier} className="flex items-center gap-1 border border-[var(--border-color)] rounded px-2 py-0.5">
                <span className="text-[var(--text-muted)]">{tier}</span>
                <button className="text-emerald-300 hover:underline" disabled={busy} onClick={() => void applyRevision({ op: 'toggle_tier', tier, enabled: true })}>On</button>
                <button className="text-zinc-400 hover:underline" disabled={busy} onClick={() => void applyRevision({ op: 'toggle_tier', tier, enabled: false })}>Off</button>
              </div>
            ))}
            {statusNote && <span className="ml-auto text-emerald-300">{statusNote}</span>}
          </div>

          <div className="p-3 rounded-xl bg-[var(--bg-secondary)]/60 border border-[var(--border-color)] flex flex-col gap-2 flex-shrink-0">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="flex items-center gap-1.5">
                <button className="btn btn-secondary text-xs" onClick={() => navigateFinding('prev')}>Prev</button>
                <button className="btn btn-secondary text-xs" onClick={() => navigateFinding('next')}>Next</button>
                <button className="btn btn-secondary text-xs" onClick={() => navigateFinding('next-uncertain')}>Next Uncertain</button>
                <span className="ml-2 font-mono text-xs text-[var(--text-muted)]">
                  Window {formatMs(viewWindow.start_ms)} – {formatMs(viewWindow.end_ms)}
                </span>
              </div>
              <div className="flex items-center gap-1.5">
                <button
                  type="button"
                  disabled={!detail.session.has_source_preview}
                  title="Play only the span between the cyan bars (Spacebar; Shift+Space plays full window)"
                  className="px-2.5 py-1 rounded text-xs font-medium bg-cyan-500/20 text-cyan-100 border border-cyan-400/40 hover:bg-cyan-500/30 disabled:opacity-40"
                  onClick={(e) => {
                    e.currentTarget.blur();
                    spacePlayModeRef.current = 'selection';
                    playSelectionRange(draftRange.start_ms, draftRange.end_ms);
                  }}
                >
                  ▶ Play Selection (Space)
                </button>
                <button
                  className={`px-2.5 py-1 rounded text-xs font-medium ${previewMode === 'original' ? 'bg-blue-500/30 text-blue-200 border border-blue-400/50' : 'bg-[var(--bg-tertiary)] text-[var(--text-muted)]'}`}
                  onClick={() => setPreviewMode('original')}
                >
                  Original (Before)
                </button>
                <button
                  className={`px-2.5 py-1 rounded text-xs font-medium ${previewMode === 'edited' ? 'bg-emerald-500/30 text-emerald-200 border border-emerald-400/50' : 'bg-[var(--bg-tertiary)] text-[var(--text-muted)]'}`}
                  onClick={() => setPreviewMode('edited')}
                >
                  Edited (After)
                </button>
                {previewMode === 'edited' && previewLoadState === 'loading' && (
                  <span className="inline-flex items-center gap-1.5 px-2 py-0.5 rounded-full bg-violet-500/20 border border-violet-400/45 text-violet-100 text-[11px] font-medium">
                    <span className="h-1.5 w-1.5 rounded-full bg-violet-300 animate-pulse" />
                    Rendering Edited preview…
                  </span>
                )}
                {previewMode === 'edited' && previewLoadState === 'error' && (
                  <span className="inline-flex items-center gap-1 px-2 py-0.5 rounded-full bg-red-500/20 border border-red-400/45 text-red-200 text-[11px] font-medium">
                    Preview failed to load
                  </span>
                )}
                {previewMode === 'edited' && previewLoadState === 'ready' && previewMeta && (
                  <div className="inline-flex items-center gap-1.5 flex-wrap">
                    <span
                      className={`inline-flex items-center gap-1 px-2 py-0.5 rounded-full border text-[11px] font-medium max-w-[360px] truncate ${
                        previewMeta.audio_mode === 'word_replace'
                          ? 'bg-violet-500/25 border-violet-400/50 text-violet-100'
                          : previewMeta.audio_mode === 'stem_mute_fallback'
                            ? 'bg-amber-500/20 border-amber-400/50 text-amber-100'
                            : previewMeta.audio_mode === 'stem_mute'
                              ? 'bg-emerald-500/20 border-emerald-400/45 text-emerald-100'
                              : 'bg-slate-700/60 border-slate-500/40 text-slate-200'
                      }`}
                      title={previewMeta.detail}
                    >
                      {previewMeta.audio_mode === 'word_replace' || previewMeta.audio_mode === 'stem_mute'
                        ? `✓ ${previewMeta.detail}`
                        : previewMeta.audio_mode === 'stem_mute_fallback'
                          ? `⚠ ${previewMeta.detail}`
                          : previewMeta.detail}
                    </span>
                    {previewMeta.audio_mode === 'stem_mute_fallback' &&
                      activeIsAudioEdit &&
                      activeReplacementText &&
                      /clean speech|actor voice/i.test(previewMeta.detail) && (
                        <button
                          type="button"
                          className="px-2 py-0.5 rounded-full bg-violet-500/25 border border-violet-400/50 hover:bg-violet-500/40 text-violet-100 text-[11px] font-medium"
                          onClick={() => setVoiceModalOpen(true)}
                        >
                          Pick Actor Voice…
                        </button>
                      )}
                  </div>
                )}
              </div>
            </div>

            {previewUrl ? (
              <video
                ref={videoRef}
                key={previewUrl}
                controls
                src={previewUrl}
                onTimeUpdate={handleVideoTimeUpdate}
                onLoadedMetadata={consumePendingSelectionPlay}
                onLoadedData={() => {
                  setPreviewLoadState('ready');
                  fetchPreviewMeta();
                }}
                onCanPlay={() => {
                  setPreviewLoadState('ready');
                  fetchPreviewMeta();
                  consumePendingSelectionPlay();
                }}
                onError={() => {
                  setPreviewLoadState('error');
                }}
                onPause={() => {
                  selectionPlayEndRef.current = null;
                }}
                onEnded={() => {
                  selectionPlayEndRef.current = null;
                }}
                className="w-full max-h-48 rounded-lg bg-black"
              />
            ) : (
              <div className="text-xs text-[var(--text-muted)] py-2">
                Attach a source MKV path when opening the session for live video and audio waveform preview.
              </div>
            )}

            <FamilyTimeline
              durationMs={detail.session.duration_ms}
              viewStartMs={viewWindow.start_ms}
              viewEndMs={viewWindow.end_ms}
              words={detail.words}
              effectiveEdits={detail.effective_edits}
              findings={timelineFindings}
              activeFindingId={activeFindingId}
              selectedFindingIds={selectedFindingIds}
              draftStartMs={draftRange.start_ms}
              draftEndMs={draftRange.end_ms}
              draftLabel={
                activeFinding
                  ? `Editing ${getModality(activeFinding).toUpperCase()} · ${activeFinding.tier ?? activeFinding.category.replace('_', ' ')}`
                  : `New ${draftCategory === 'sexual_scene' ? 'VIDEO' : 'AUDIO'} selection`
              }
              playheadMs={playheadMs}
              peaks={peaks}
              onChangeDraft={(s, e) => {
                spacePlayModeRef.current = 'selection';
                setDraftRange({ start_ms: s, end_ms: e });
              }}
              onCommitDraft={(s, e) => {
                spacePlayModeRef.current = 'selection';
                autoCommitActiveRange(s, e);
              }}
              onSeek={handleSeek}
              onZoom={handleZoom}
              onPan={handlePan}
              onFitSelection={() => setViewWindow(windowAround(draftRange.start_ms, draftRange.end_ms, detail.session.duration_ms))}
              onWordActionMenu={openWordMenu}
              onMarqueeSelect={handleMarqueeSelect}
              onSelectFinding={(fid) => {
                const found = detail.findings.find((f) => f.finding_id === fid);
                if (found) {
                  focusRange(found.effective_start_ms, found.effective_end_ms, found.finding_id);
                }
              }}
            />

            {/* Multi-select batch action bar */}
            {selectedFindingIds.length > 0 && (() => {
              const selRows = detail.findings.filter((f) => selectedFindingIds.includes(f.finding_id));
              const selVid = selRows.filter((f) => getModality(f) === 'video').length;
              const selAud = selRows.length - selVid;
              return (
                <div className="flex flex-wrap items-center gap-2 rounded-lg border border-indigo-400/50 bg-indigo-500/15 px-3 py-2 text-xs">
                  <span className="font-semibold text-indigo-100">
                    Selected {selRows.length} items
                  </span>
                  <span className="text-indigo-200/80">
                    ({selVid} Video · {selAud} Audio)
                  </span>
                  <button
                    type="button"
                    disabled={busy}
                    className="px-2.5 py-1 rounded bg-rose-500/90 hover:bg-rose-400 text-white font-semibold disabled:opacity-40"
                    onClick={() => handleGroupSelected(selectedFindingIds, 'skip')}
                  >
                    Group as 1 Skip
                  </button>
                  <button
                    type="button"
                    disabled={busy}
                    className="px-2.5 py-1 rounded bg-amber-500/90 hover:bg-amber-400 text-slate-950 font-semibold disabled:opacity-40"
                    onClick={() => handleGroupSelected(selectedFindingIds, 'mute')}
                  >
                    Group as 1 Mute
                  </button>
                  <button
                    type="button"
                    disabled={busy}
                    className="px-2.5 py-1 rounded bg-emerald-600/90 hover:bg-emerald-500 text-white font-semibold disabled:opacity-40"
                    onClick={() => handleBatchIgnore(selectedFindingIds)}
                  >
                    Delete / Ignore All ({selRows.length})
                  </button>
                  <button
                    type="button"
                    className="ml-auto text-[var(--text-muted)] hover:text-white underline"
                    onClick={() => setSelectedFindingIds([])}
                  >
                    Clear (Esc)
                  </button>
                </div>
              );
            })()}

            {/* Unified Action Bar */}
            <div className="flex flex-wrap items-center gap-2 pt-1 border-t border-[var(--border-color)] text-xs">
              <span className="font-mono text-cyan-200">
                {formatMs(draftRange.start_ms)} – {formatMs(draftRange.end_ms)} ({((draftRange.end_ms - draftRange.start_ms) / 1000).toFixed(2)}s)
              </span>
              <button
                className="px-2 py-1 rounded bg-[var(--bg-tertiary)] hover:bg-slate-600 text-white"
                disabled={playheadMs === null}
                onClick={() => {
                  if (playheadMs === null) return;
                  const nextStart = Math.min(draftRange.end_ms - 20, playheadMs);
                  setDraftRange({ start_ms: nextStart, end_ms: draftRange.end_ms });
                  autoCommitActiveRange(nextStart, draftRange.end_ms);
                }}
              >
                Start @ Playhead [
              </button>
              <button
                className="px-2 py-1 rounded bg-[var(--bg-tertiary)] hover:bg-slate-600 text-white"
                disabled={playheadMs === null}
                onClick={() => {
                  if (playheadMs === null) return;
                  const nextEnd = Math.max(draftRange.start_ms + 20, playheadMs);
                  setDraftRange({ start_ms: draftRange.start_ms, end_ms: nextEnd });
                  autoCommitActiveRange(draftRange.start_ms, nextEnd);
                }}
              >
                End @ Playhead ]
              </button>
              {!activeFinding && (
                <select
                  className="input text-xs py-1"
                  value={draftCategory}
                  onChange={(e) => setDraftCategory(e.target.value as 'sexual_dialogue' | 'profanity' | 'sexual_scene')}
                >
                  <option value="sexual_dialogue">Audio · Sexual dialogue</option>
                  <option value="sexual_scene">Video · Sexual scene</option>
                  <option value="profanity">Audio · Profanity</option>
                </select>
              )}
              {swallowPreview.forSkip > 0 && (
                <span className="px-2 py-0.5 rounded bg-cyan-500/20 border border-cyan-400/40 text-cyan-200 font-medium">
                  {swallowPreview.forMute === swallowPreview.forSkip
                    ? `Will swallow ${swallowPreview.forSkip} flag${swallowPreview.forSkip === 1 ? '' : 's'}`
                    : `Skip swallows ${swallowPreview.forSkip} · Mute swallows ${swallowPreview.forMute}`}
                </span>
              )}
              <button className="px-3 py-1 rounded bg-amber-500/90 hover:bg-amber-400 text-slate-950 font-semibold" disabled={busy} onClick={() => commitDraftAction('mute')}>
                Mute
              </button>
              <button className="px-3 py-1 rounded bg-rose-500/90 hover:bg-rose-400 text-white font-semibold" disabled={busy} onClick={() => commitDraftAction('skip')}>
                Skip / Cut
              </button>
              <button
                className="px-3 py-1 rounded bg-emerald-600/90 hover:bg-emerald-500 text-white font-semibold"
                disabled={busy}
                title="Ignore this suggestion and remove it from timeline (Delete key)"
                onClick={() => commitDraftAction('restore')}
              >
                Ignore (Del)
              </button>
              <button
                className="px-2.5 py-1 rounded bg-sky-600/80 hover:bg-sky-500 text-white font-medium disabled:opacity-40"
                disabled={!detail.session.has_source_preview || busy}
                title="Run Nyra forced alignment for 1 minute before and after this selection"
                onClick={() => void handleAlignWindow()}
              >
                Tighten ±1m (Nyra)
              </button>
              {activeFinding && (
                <button className="ml-auto text-[var(--text-muted)] hover:text-white underline" onClick={() => setActiveFindingId(null)}>
                  Save as new cut instead
                </button>
              )}
            </div>

            {activeIsAudioEdit && draftRange && activeId && (
              <div className="rounded-lg border border-violet-500/30 bg-violet-500/5 px-3 py-2 flex flex-col gap-1.5 text-xs">
                <div className="flex flex-wrap items-center gap-2">
                  <span className="font-semibold text-violet-200">Word Replace (optional):</span>
                  {activeReplacementText && (
                    <span className="px-2 py-0.5 rounded-full bg-violet-500/30 border border-violet-400/55 text-violet-100 font-semibold">
                      Replaced → &ldquo;{activeReplacementText}&rdquo;
                    </span>
                  )}
                  {(activeSuggestions?.flagged_text || activeFinding?.flagged_text) && (
                    <span className="font-mono text-rose-200 bg-rose-500/15 px-1.5 py-0.5 rounded">
                      &ldquo;{activeSuggestions?.flagged_text || activeFinding?.flagged_text}&rdquo;
                    </span>
                  )}
                  {draftHasUnalignedWords && (
                    <button
                      type="button"
                      disabled={busy || !detail.session.has_source_preview}
                      title="Selected word(s) use approximate Whisper timing (dashed border). Click to run Nyra alignment ±1 min."
                      className="px-2 py-0.5 rounded-full bg-amber-500/20 border border-amber-400/50 text-amber-100 hover:bg-amber-500/30 font-medium disabled:opacity-40"
                      onClick={() => void handleAlignWindow()}
                    >
                      ⚠ Approx timing — Tighten ±1m (Nyra)
                    </button>
                  )}
                  {activeSuggestions && (
                    <span className="text-[var(--text-muted)]">
                      {activeSuggestions.original_syllables} syl · {activeSuggestions.duration_ms} ms · {activeSuggestions.inferred_role}
                    </span>
                  )}
                  <label className="ml-auto inline-flex items-center gap-1.5 text-[11px] text-[var(--text-muted)]">
                    <span>Surround:</span>
                    <select
                      value={detail?.session.surround_mute_mode ?? 'front_lcr'}
                      onChange={(e) =>
                        void handleSurroundModeChange(
                          e.target.value as 'front_lcr' | 'full_mix' | 'center_only',
                        )
                      }
                      title="Which surround channels to run vocal-stem muting on (Front L+C+R stops voices panned into L/R)"
                      className="rounded bg-[var(--bg-primary)] border border-[var(--border-color)] px-1.5 py-0.5 text-[11px] text-white"
                    >
                      <option value="front_lcr">Front L+C+R</option>
                      <option value="full_mix">All Non-LFE</option>
                      <option value="center_only">Center Only</option>
                    </select>
                  </label>
                  <button
                    type="button"
                    disabled={replaceBusy}
                    className="px-2 py-0.5 rounded bg-[var(--bg-tertiary)] text-cyan-200 hover:bg-slate-600 disabled:opacity-50"
                    onClick={() => void fetchSuggestions(activeId, draftRange.start_ms, draftRange.end_ms, true)}
                  >
                    {replaceBusy ? 'Thinking…' : 'More AI ideas'}
                  </button>
                </div>
                {activeSuggestions && activeSuggestions.suggestions.length > 0 && (
                  <div className="flex flex-wrap items-center gap-1.5">
                    {activeSuggestions.suggestions.map((sug) => {
                      const fitStyle =
                        sug.fit === 'great'
                          ? 'border-emerald-400/50 bg-emerald-500/15 text-emerald-100 hover:bg-emerald-500/25'
                          : sug.fit === 'tight'
                            ? 'border-amber-400/50 bg-amber-500/15 text-amber-100 hover:bg-amber-500/25'
                            : 'border-slate-500/50 bg-slate-700/40 text-slate-200 hover:bg-slate-600/50';
                      return (
                        <button
                          key={`${sug.source}-${sug.word}`}
                          type="button"
                          title={`${sug.reason} (${sug.estimated_ratio.toFixed(2)}× est. timing · ${sug.source})`}
                          className={`px-2 py-0.5 rounded border text-[11px] transition ${fitStyle}`}
                          onClick={() => {
                            setReplaceDraft(sug.word);
                            commitDraftAction('mute', sug.word);
                          }}
                        >
                          {sug.word}{' '}
                          <span className="opacity-70 font-mono text-[10px]">
                            {sug.syllables}s · {sug.estimated_ratio.toFixed(2)}×
                          </span>
                        </button>
                      );
                    })}
                  </div>
                )}
                <div className="flex flex-wrap items-center gap-2">
                  <input
                    type="text"
                    maxLength={60}
                    value={replaceDraft}
                    onChange={(event) => setReplaceDraft(event.target.value)}
                    placeholder='Custom word or short phrase (e.g. "butt", or select full phrase)…'
                    className="flex-1 min-w-[180px] rounded bg-[var(--bg-primary)] border border-[var(--border-color)] px-2 py-1 text-xs text-white"
                  />
                  <button
                    type="button"
                    disabled={busy || !replaceDraft.trim()}
                    className="inline-flex items-center gap-1.5 px-2.5 py-1 rounded bg-violet-600/90 hover:bg-violet-500 text-white font-semibold disabled:opacity-40"
                    onClick={() => commitDraftAction('mute', replaceDraft)}
                  >
                    {busy && <span className="h-1.5 w-1.5 rounded-full bg-white animate-pulse" />}
                    {busy ? 'Applying…' : 'Apply Replace'}
                  </button>
                  <button
                    type="button"
                    disabled={busy || !(activeReplacementText || replaceDraft.trim())}
                    title="Pick specific nearby words spoken by this actor to clone their voice accurately"
                    className={`inline-flex items-center gap-1.5 px-2.5 py-1 rounded border font-medium disabled:opacity-40 ${
                      activeVoiceRefSpans.length > 0
                        ? 'bg-emerald-500/20 border-emerald-400/50 text-emerald-100 hover:bg-emerald-500/30'
                        : 'bg-slate-800 border-violet-400/45 text-violet-100 hover:bg-violet-500/20'
                    }`}
                    onClick={() => setVoiceModalOpen(true)}
                  >
                    {activeVoiceRefSpans.length > 0
                      ? `Actor Voice: ${activeVoiceRefSec.toFixed(1)}s (${activeVoiceRefSpans.length})`
                      : 'Pick Actor Voice…'}
                  </button>
                  <button
                    type="button"
                    disabled={busy || !activeReplacementText}
                    className="px-2.5 py-1 rounded bg-[var(--bg-tertiary)] hover:bg-slate-600 text-slate-200 disabled:opacity-40"
                    onClick={() => {
                      setReplaceDraft('');
                      commitDraftAction('mute', null);
                    }}
                  >
                    Clear (Stem Mute)
                  </button>
                </div>
              </div>
            )}

            {activeIsSkipEdit && draftRange && (
              <div className="rounded-lg border border-rose-500/30 bg-rose-500/5 px-3 py-2 flex flex-col gap-1.5 text-xs">
                <div className="flex flex-wrap items-center gap-2">
                  <span className="font-semibold text-rose-200">Cut Transition:</span>
                  <span className="px-2 py-0.5 rounded-full bg-rose-500/20 border border-rose-400/40 text-rose-100 font-medium">
                    {activeSkipTransition
                      ? formatTransitionBadge(activeSkipTransition, activeSkipTransitionMs ?? defaultSkipTransitionMs)
                      : `Default (${formatTransitionBadge(defaultSkipTransition, defaultSkipTransitionMs)})`}
                  </span>
                  {adjacentShortClipMs !== null && (
                    <span className="px-2 py-0.5 rounded-full bg-amber-500/20 border border-amber-400/45 text-amber-100 text-[11px]">
                      ⚠ Short clip nearby ({(adjacentShortClipMs / 1000).toFixed(2)}s) — auto-clamps or stays hard cut
                    </span>
                  )}
                </div>
                <div className="flex flex-wrap items-center gap-1.5">
                  <button
                    type="button"
                    disabled={busy}
                    className={`px-2 py-0.5 rounded border transition disabled:opacity-40 ${
                      activeSkipTransition === null
                        ? 'border-cyan-400/70 bg-cyan-500/25 text-cyan-100 font-semibold'
                        : 'border-[var(--border-color)] bg-[var(--bg-tertiary)] text-slate-200 hover:bg-slate-600'
                    }`}
                    onClick={() => commitDraftAction('skip', undefined, { mode: null, ms: null })}
                  >
                    Default ({TRANSITION_LABELS[defaultSkipTransition]})
                  </button>
                  {(['cut', 'dip_to_black', 'dissolve'] as const).map((mode) => (
                    <button
                      key={mode}
                      type="button"
                      disabled={busy}
                      className={`px-2 py-0.5 rounded border transition disabled:opacity-40 ${
                        activeSkipTransition === mode
                          ? 'border-rose-400/70 bg-rose-500/30 text-white font-semibold'
                          : 'border-[var(--border-color)] bg-[var(--bg-tertiary)] text-slate-200 hover:bg-slate-600'
                      }`}
                      onClick={() =>
                        commitDraftAction('skip', undefined, {
                          mode,
                          ms: mode === 'cut' ? null : (activeSkipTransitionMs ?? defaultSkipTransitionMs),
                        })
                      }
                    >
                      {TRANSITION_LABELS[mode]}
                    </button>
                  ))}
                </div>
                {effectiveSkipMode !== 'cut' && (
                  <div className="flex flex-wrap items-center gap-1.5">
                    <span className="text-[var(--text-muted)]">Length:</span>
                    {[200, 400, 500, 800, 1000, 1500].map((ms) => (
                      <button
                        key={ms}
                        type="button"
                        disabled={busy}
                        className={`px-2 py-0.5 rounded border font-mono text-[11px] transition disabled:opacity-40 ${
                          effectiveSkipMs === ms
                            ? 'border-rose-400/70 bg-rose-500/30 text-white font-semibold'
                            : 'border-[var(--border-color)] bg-[var(--bg-primary)] text-slate-200 hover:bg-slate-700'
                        }`}
                        onClick={() => {
                          setTransitionMsDraft(String(ms));
                          commitDraftAction('skip', undefined, { mode: effectiveSkipMode, ms });
                        }}
                      >
                        {(ms / 1000).toFixed(1)}s
                      </button>
                    ))}
                    <input
                      type="number"
                      min={100}
                      max={2000}
                      step={50}
                      value={transitionMsDraft}
                      onChange={(e) => setTransitionMsDraft(e.target.value)}
                      aria-label="Custom transition milliseconds"
                      className="w-20 rounded bg-[var(--bg-primary)] border border-[var(--border-color)] px-2 py-0.5 text-[11px] font-mono text-white"
                    />
                    <span className="text-[var(--text-muted)] text-[11px]">ms</span>
                    <button
                      type="button"
                      disabled={busy}
                      className="px-2 py-0.5 rounded bg-rose-600/90 hover:bg-rose-500 text-white font-semibold disabled:opacity-40"
                      onClick={() => {
                        const parsed = Math.max(100, Math.min(2000, Math.round(Number(transitionMsDraft) || defaultSkipTransitionMs)));
                        setTransitionMsDraft(String(parsed));
                        commitDraftAction('skip', undefined, { mode: effectiveSkipMode, ms: parsed });
                      }}
                    >
                      Apply
                    </button>
                    <span className="text-[11px] text-[var(--text-muted)]">
                      {effectiveSkipMode === 'dip_to_black'
                        ? 'Audio fades smoothly to silence and back in.'
                        : 'Audio crossfades with video (shortens output slightly).'}
                    </span>
                  </div>
                )}
              </div>
            )}

            {/* Full-movie overview bar */}
            <div className="relative h-2.5 rounded bg-[var(--bg-tertiary)] overflow-hidden">
              {detail.effective_edits.map((edit, idx) => {
                const left = (edit.start_ms / detail.session.duration_ms) * 100;
                const width = Math.max(0.3, ((edit.end_ms - edit.start_ms) / detail.session.duration_ms) * 100);
                return (
                  <button
                    key={`${edit.start_ms}-${idx}`}
                    type="button"
                    title={
                      edit.action === 'mute' && edit.replacement_text
                        ? `replace → "${edit.replacement_text}" ${formatMs(edit.start_ms)}–${formatMs(edit.end_ms)}`
                        : `${edit.action} ${formatMs(edit.start_ms)}–${formatMs(edit.end_ms)}`
                    }
                    onClick={() => focusRange(edit.start_ms, edit.end_ms, null)}
                    style={{ left: `${left}%`, width: `${width}%` }}
                    className={`absolute top-0 bottom-0 ${
                      edit.action === 'skip'
                        ? 'bg-rose-500/85'
                        : edit.replacement_text
                          ? 'bg-violet-400/90'
                          : 'bg-amber-400/85'
                    }`}
                  />
                );
              })}
              {detail.findings
                .filter((row) => getModality(row) === 'video' && row.decision !== 'restore' && row.decision !== 'disabled')
                .map((row) => {
                  const left = (row.effective_start_ms / detail.session.duration_ms) * 100;
                  const width = Math.max(0.35, ((row.effective_end_ms - row.effective_start_ms) / detail.session.duration_ms) * 100);
                  return (
                    <div
                      key={`vid-${row.finding_id}`}
                      style={{ left: `${left}%`, width: `${width}%` }}
                      className="pointer-events-none absolute top-0 h-1 bg-fuchsia-400"
                    />
                  );
                })}
              <div
                style={{
                  left: `${(viewWindow.start_ms / detail.session.duration_ms) * 100}%`,
                  width: `${Math.max(0.8, ((viewWindow.end_ms - viewWindow.start_ms) / detail.session.duration_ms) * 100)}%`,
                }}
                className="pointer-events-none absolute top-0 bottom-0 border border-cyan-300 bg-cyan-300/20"
              />
            </div>
          </div>

          <div className="flex-1 min-h-0 grid grid-cols-1 lg:grid-cols-2 gap-3 overflow-hidden">
            <div className="flex flex-col min-h-0 rounded-xl border border-[var(--border-color)] bg-[var(--bg-secondary)]/40 overflow-hidden">
              <div className="p-2.5 border-b border-[var(--border-color)] flex flex-wrap items-center justify-between gap-2 text-xs">
                <span className="font-semibold text-white">What was filtered? ({filteredFindings.length})</span>
                <div className="flex flex-wrap gap-1">
                  {(['all', 'video', 'audio', 'replaced', 'uncertain', 'profanity', 'restored'] as const).map((mode) => (
                    <button
                      key={mode}
                      onClick={() => setFilterMode(mode)}
                      className={`px-2 py-0.5 rounded capitalize ${
                        filterMode === mode
                          ? mode === 'replaced'
                            ? 'bg-violet-500/40 text-violet-100 border border-violet-400/50'
                            : 'bg-indigo-500/40 text-white'
                          : mode === 'replaced' && replacedCount > 0
                            ? 'bg-[var(--bg-tertiary)] text-violet-200 hover:bg-violet-500/20'
                            : 'bg-[var(--bg-tertiary)] text-[var(--text-muted)]'
                      }`}
                    >
                      {mode === 'restored'
                        ? `Ignored (${ignoredCount})`
                        : mode === 'video'
                          ? `Video (${videoCount})`
                          : mode === 'audio'
                            ? `Audio (${audioCount})`
                            : mode === 'replaced'
                              ? `Replaced (${replacedCount})`
                              : mode}
                    </button>
                  ))}
                  <button
                    onClick={() => setSortMode((s) => (s === 'uncertain' ? 'timeline' : 'uncertain'))}
                    className="px-2 py-0.5 rounded bg-[var(--bg-tertiary)] text-blue-300"
                  >
                    {sortMode}
                  </button>
                </div>
              </div>
              <div className="flex-1 overflow-y-auto p-2.5 space-y-1.5">
                {filteredFindings.map((row) => (
                  <div
                    key={row.finding_id}
                    className={`p-2.5 rounded-lg border text-xs transition ${
                      activeFindingId === row.finding_id
                        ? 'border-cyan-400 bg-cyan-500/10'
                        : selectedFindingIds.includes(row.finding_id)
                          ? 'border-indigo-400 bg-indigo-500/15'
                          : 'border-[var(--border-color)] bg-[var(--bg-tertiary)]/30 hover:bg-[var(--bg-tertiary)]/60'
                    }`}
                  >
                    <button
                      type="button"
                      onClick={() => focusRange(row.effective_start_ms, row.effective_end_ms, row.finding_id)}
                      className="w-full text-left"
                    >
                      <div className="flex items-center justify-between gap-2">
                        <span className="font-mono text-white hover:underline">
                          {formatMs(row.effective_start_ms)} – {formatMs(row.effective_end_ms)}
                        </span>
                        <span className="text-[var(--text-muted)]">{((row.effective_end_ms - row.effective_start_ms) / 1000).toFixed(2)}s</span>
                      </div>
                      <div className="flex flex-wrap items-center gap-1.5 mt-1">
                        {getModality(row) === 'video' ? (
                          <span className="px-1.5 py-0.5 rounded bg-fuchsia-500/25 border border-fuchsia-400/40 text-fuchsia-200 font-semibold uppercase">
                            Video
                          </span>
                        ) : (
                          <span className="px-1.5 py-0.5 rounded bg-sky-500/20 border border-sky-400/35 text-sky-200 font-semibold uppercase">
                            Audio
                          </span>
                        )}
                        <span className="px-1.5 py-0.5 rounded bg-slate-700/70 text-slate-200">{row.tier ?? row.category.replace('_', ' ')}</span>
                        {row.replacement_text && (
                          <span className="px-1.5 py-0.5 rounded bg-violet-500/25 border border-violet-400/40 text-violet-100">
                            → &ldquo;{row.replacement_text}&rdquo;
                          </span>
                        )}
                        {row.decision === 'skip' && row.transition && (
                          <span className="px-1.5 py-0.5 rounded bg-rose-500/20 border border-rose-400/35 text-rose-100">
                            {formatTransitionBadge(row.transition, row.transition_ms ?? defaultSkipTransitionMs)}
                          </span>
                        )}
                        {row.uncertain && <span className="px-1.5 py-0.5 rounded bg-sky-500/20 text-sky-300">uncertain</span>}
                        {row.decision === 'disabled' && (
                          <span className="px-1.5 py-0.5 rounded bg-zinc-600/30 text-zinc-400 uppercase font-semibold">off</span>
                        )}
                      </div>
                    </button>
                    {row.decision !== 'disabled' && (
                      <div className="flex items-center gap-1.5 mt-2">
                        <button
                          type="button"
                          disabled={busy}
                          onClick={() => {
                            if (activeFindingId === row.finding_id) {
                              rememberIndexBeforeDelete(row.finding_id);
                              setActiveFindingId(null);
                            }
                            void applyRevision({ op: 'override', finding_id: row.finding_id, decision: 'restore' }, 'Moved to Ignored (Ctrl+Z to undo).');
                          }}
                          className={`px-2.5 py-0.5 rounded transition ${
                            row.decision === 'restore'
                              ? 'bg-emerald-500/90 text-slate-950 font-semibold'
                              : 'bg-zinc-700/80 text-zinc-200 hover:bg-emerald-600/70 hover:text-white'
                          }`}
                        >
                          {row.decision === 'restore' ? 'Ignored' : 'Ignore'}
                        </button>
                        <button
                          type="button"
                          disabled={busy}
                          onClick={() => void applyRevision({ op: 'override', finding_id: row.finding_id, decision: 'mute' }, 'Set finding to MUTE.')}
                          className={`px-2.5 py-0.5 rounded transition ${
                            row.decision === 'mute'
                              ? 'bg-amber-500/90 text-slate-950 font-semibold'
                              : 'bg-zinc-700/80 text-zinc-200 hover:bg-amber-600/70 hover:text-white'
                          }`}
                        >
                          Mute
                        </button>
                        <button
                          type="button"
                          disabled={busy}
                          onClick={() => void applyRevision({ op: 'override', finding_id: row.finding_id, decision: 'skip' }, 'Set finding to SKIP.')}
                          className={`px-2.5 py-0.5 rounded transition ${
                            row.decision === 'skip'
                              ? 'bg-rose-500/90 text-white font-semibold'
                              : 'bg-zinc-700/80 text-zinc-200 hover:bg-rose-600/70 hover:text-white'
                          }`}
                        >
                          Skip
                        </button>
                      </div>
                    )}
                  </div>
                ))}
              </div>
            </div>

            <div className="flex flex-col min-h-0 rounded-xl border border-[var(--border-color)] bg-[var(--bg-secondary)]/40 overflow-hidden">
              <div className="px-2.5 pt-2 pb-1.5 border-b border-[var(--border-color)] flex flex-wrap items-center justify-between gap-2 text-xs">
                <div className="inline-flex rounded border border-[var(--border-color)] overflow-hidden">
                  <button
                    type="button"
                    onClick={() => setRightPaneTab('transcript')}
                    className={`px-2.5 py-1 font-medium transition ${
                      rightPaneTab === 'transcript'
                        ? 'bg-cyan-500/25 text-white'
                        : 'text-[var(--text-muted)] hover:text-white'
                    }`}
                  >
                    Transcript{detail.words.length > 0 ? ` (${detail.words.length.toLocaleString()})` : ''}
                  </button>
                  <button
                    type="button"
                    onClick={() => setRightPaneTab('language')}
                    className={`px-2.5 py-1 border-l border-[var(--border-color)] font-medium inline-flex items-center gap-1.5 transition ${
                      rightPaneTab === 'language'
                        ? 'bg-amber-500/25 text-white'
                        : 'text-[var(--text-muted)] hover:text-white'
                    }`}
                  >
                    <span>Language Audit</span>
                    {leftInLanguageCount > 0 && (
                      <span className="px-1.5 py-0.5 rounded-full bg-rose-500/30 text-rose-100 font-mono text-[10px] leading-none">
                        {leftInLanguageCount}
                      </span>
                    )}
                  </button>
                </div>
                {transcribeState?.status === 'running' && (
                  <span className="inline-flex items-center gap-1.5 text-[11px] text-sky-200">
                    <span className="h-1.5 w-1.5 rounded-full bg-sky-300 animate-pulse" />
                    Transcribing {(transcribeState.progress_pct ?? 0).toFixed(0)}%
                  </span>
                )}
              </div>
              {rightPaneTab === 'language' ? (
                <FamilyLanguageAudit
                  words={detail.words}
                  effectiveEdits={detail.effective_edits}
                  busy={busy}
                  hasSourcePreview={detail.session.has_source_preview}
                  transcribeState={transcribeState}
                  onStartTranscribe={() => void handleStartAudioTranscribe()}
                  onJumpToWord={(s, e) => {
                    const matched = detail.findings.find(
                      (row) =>
                        row.decision !== 'restore' &&
                        row.decision !== 'disabled' &&
                        row.effective_end_ms > s &&
                        row.effective_start_ms < e,
                    );
                    focusRange(
                      matched ? matched.effective_start_ms : s,
                      matched ? matched.effective_end_ms : e,
                      matched ? matched.finding_id : null,
                    );
                  }}
                  onMuteSpan={(s, e, label) => {
                    void applyRevision(
                      {
                        op: 'add_manual',
                        category: 'profanity',
                        action: 'mute',
                        start_ms: s,
                        end_ms: e,
                        uncertain: false,
                      },
                      `Muted "${label}" (Ctrl+Z to undo).`,
                    );
                  }}
                  onReplaceSpan={(s, e) => {
                    setDraftCategory('profanity');
                    focusRange(s, e, null);
                  }}
                  onBatchMute={(items, label) => {
                    void applyRevision(
                      {
                        op: 'batch_add_manual',
                        items: items.map((it) => ({
                          start_ms: it.start_ms,
                          end_ms: it.end_ms,
                          action: 'mute',
                          category: 'profanity',
                        })),
                      },
                      `Muted ${items.length} word${items.length === 1 ? '' : 's'} from ${label} (Ctrl+Z to undo).`,
                    );
                  }}
                />
              ) : (
                <>
              <div className="p-2.5 border-b border-[var(--border-color)] flex flex-wrap items-center gap-2 text-xs">
                <div className="relative flex-1 min-w-[140px] flex items-center">
                  <input
                    className="w-full rounded bg-slate-950/90 border border-slate-500/70 focus:border-cyan-400 focus:outline-none px-2.5 py-1 pr-7 text-xs text-white placeholder:text-slate-400"
                    placeholder="Search words…"
                    value={wordSearch}
                    onChange={(e) => setWordSearch(e.target.value)}
                  />
                  {wordSearch && (
                    <button
                      type="button"
                      aria-label="Clear transcript search"
                      onClick={() => setWordSearch('')}
                      className="absolute right-1.5 text-slate-400 hover:text-white px-1 text-sm leading-none"
                    >
                      ×
                    </button>
                  )}
                </div>
                <input
                  className="w-24 rounded bg-slate-950/90 border border-slate-500/70 focus:border-cyan-400 focus:outline-none px-2 py-1 text-xs font-mono text-white placeholder:text-slate-400"
                  placeholder="MM:SS"
                  value={jumpInput}
                  onChange={(e) => setJumpInput(e.target.value)}
                  onKeyDown={(e) => { if (e.key === 'Enter') handleJump(); }}
                />
                <button className="btn btn-secondary text-xs" onClick={handleJump}>Jump</button>
                <button className="btn btn-secondary text-xs" onClick={() => setWordOffset((o) => Math.max(0, o - WINDOW_WORDS))}>←</button>
                <button className="btn btn-secondary text-xs" onClick={() => setWordOffset((o) => Math.min(Math.max(0, detail.words.length - WINDOW_WORDS), o + WINDOW_WORDS))}>→</button>
              </div>
              <div className="flex-1 overflow-y-auto p-3 leading-relaxed text-sm flex flex-wrap content-start gap-1">
                {detail.words.length === 0 ? (
                  <div className="w-full py-6 text-center text-xs text-[var(--text-muted)] space-y-2">
                    <p>No local transcript attached to this review session yet.</p>
                    <button
                      type="button"
                      disabled={!detail.session.has_source_preview || busy || transcribeState?.status === 'running'}
                      onClick={() => void handleStartAudioTranscribe()}
                      className="btn btn-primary text-xs"
                    >
                      {transcribeState?.status === 'running'
                        ? `Transcribing… ${(transcribeState.progress_pct ?? 0).toFixed(0)}%`
                        : 'Generate Fast Audio Transcript'}
                    </button>
                  </div>
                ) : (
                visibleWords.map((word) => {
                  const state = wordStatus(word);
                  const inDraft = word.end_ms > draftRange.start_ms && word.start_ms < draftRange.end_ms;
                  return (
                    <button
                      key={word.index}
                      type="button"
                      title={`${formatMs(word.start_ms)}–${formatMs(word.end_ms)}${word.aligned ? ' (Nyra)' : ' (approx)'}${state?.kind === 'replace' && state.replacementText ? ` · Replaced → "${state.replacementText}"` : ''} · Click to seek · Ctrl+Click for options`}
                      onClick={(e) => {
                        if (e.ctrlKey || e.metaKey) {
                          e.preventDefault();
                          openWordMenu(word, e.clientX, e.clientY);
                        } else {
                          handleSelectWord(word, e.shiftKey);
                        }
                      }}
                      onContextMenu={(e) => {
                        e.preventDefault();
                        openWordMenu(word, e.clientX, e.clientY);
                      }}
                      className={`px-1 rounded transition ${
                        inDraft
                          ? 'ring-1 ring-cyan-300 bg-cyan-500/30 text-white'
                          : state?.kind === 'skip'
                            ? 'bg-rose-500/30 text-rose-100 line-through'
                            : state?.kind === 'replace'
                              ? 'bg-violet-500/30 text-violet-100 border border-violet-400/45'
                              : state?.kind === 'mute'
                                ? 'bg-amber-400/25 text-amber-100'
                                : 'hover:bg-[var(--bg-tertiary)] text-[var(--text-primary)]'
                      } ${!word.aligned ? 'border-b border-dashed border-zinc-500/60' : ''}`}
                    >
                      {word.text}
                      {state?.kind === 'replace' && state.replacementText && (
                        <span className="ml-1 text-[11px] text-violet-200 font-semibold">
                          → {state.replacementText}
                        </span>
                      )}
                    </button>
                  );
                }))}
              </div>
                </>
              )}
            </div>
          </div>
        </>
      )}

      {wordMenu && draftRange && (
        <div
          style={{ left: `${wordMenu.x}px`, top: `${wordMenu.y}px` }}
          onClick={(e) => e.stopPropagation()}
          className="fixed z-50 w-60 rounded-lg border border-cyan-400/50 bg-slate-900/95 shadow-2xl p-1.5 text-xs flex flex-col gap-0.5"
        >
          <div className="px-2 py-1 border-b border-slate-700/80 text-slate-300 truncate">
            <span className="font-semibold text-white">&ldquo;{wordMenu.word.text}&rdquo;</span>{' '}
            <span className="font-mono text-[10px] text-slate-400">
              {formatMs(wordMenu.word.start_ms)}–{formatMs(wordMenu.word.end_ms)}
            </span>
          </div>
          <button
            type="button"
            className="text-left px-2 py-1.5 rounded hover:bg-cyan-500/20 text-white"
            onClick={() => {
              const w = wordMenu.word;
              const next = { start_ms: w.start_ms, end_ms: Math.max(w.start_ms + 20, w.end_ms) };
              setActiveFindingId(null);
              spacePlayModeRef.current = 'selection';
              setSelAnchor(w.index);
              setDraftRange(next);
              setPlayheadMs(next.start_ms);
              setWordMenu(null);
            }}
          >
            Select just this word
          </button>
          <button
            type="button"
            className="text-left px-2 py-1.5 rounded hover:bg-cyan-500/20 text-white"
            onClick={() => {
              const nextStart = Math.min(draftRange.end_ms - 20, wordMenu.word.start_ms);
              setDraftRange({ start_ms: nextStart, end_ms: draftRange.end_ms });
              autoCommitActiveRange(nextStart, draftRange.end_ms);
              setWordMenu(null);
            }}
          >
            Set selection Start here [
          </button>
          <button
            type="button"
            className="text-left px-2 py-1.5 rounded hover:bg-cyan-500/20 text-white"
            onClick={() => {
              const nextEnd = Math.max(draftRange.start_ms + 20, wordMenu.word.end_ms);
              setDraftRange({ start_ms: draftRange.start_ms, end_ms: nextEnd });
              autoCommitActiveRange(draftRange.start_ms, nextEnd);
              setWordMenu(null);
            }}
          >
            Set selection End here ]
          </button>
          {(() => {
            const w = wordMenu.word;
            const endMs = Math.max(w.start_ms + 20, w.end_ms);
            const overlappingAudio = (detail?.findings ?? []).filter(
              (f) =>
                getModality(f) === 'audio' &&
                f.decision !== 'restore' &&
                f.decision !== 'disabled' &&
                f.effective_end_ms > w.start_ms &&
                f.effective_start_ms < endMs,
            );
            return (
              <button
                type="button"
                disabled={busy}
                className="text-left px-2 py-1.5 rounded hover:bg-amber-500/25 text-amber-200 disabled:opacity-40"
                onClick={() => {
                  setWordMenu(null);
                  const opBody =
                    overlappingAudio.length > 0
                      ? {
                          op: 'group_findings',
                          finding_ids: overlappingAudio.map((f) => f.finding_id),
                          action: 'mute',
                          start_ms: w.start_ms,
                          end_ms: endMs,
                        }
                      : {
                          op: 'add_manual',
                          category: 'profanity',
                          action: 'mute',
                          start_ms: w.start_ms,
                          end_ms: endMs,
                          uncertain: false,
                        };
                  const note =
                    overlappingAudio.length > 0
                      ? `Collapsed ${overlappingAudio.length} flag${overlappingAudio.length === 1 ? '' : 's'} down to MUTE "${w.text}" (Ctrl+Z to undo).`
                      : `Added MUTE for "${w.text}".`;
                  void applyRevision(opBody, note).then((updated) => {
                    if (!updated) return;
                    const created =
                      updated.findings.find(
                        (row) =>
                          row.finding_id.startsWith('manual-') &&
                          row.effective_start_ms === w.start_ms &&
                          row.effective_end_ms === endMs,
                      ) ??
                      updated.findings.find(
                        (row) => row.effective_start_ms === w.start_ms && row.effective_end_ms === endMs,
                      );
                    if (created) {
                      spacePlayModeRef.current = 'selection';
                      setSelectedFindingIds([]);
                      setActiveFindingId(created.finding_id);
                      setDraftRange({ start_ms: w.start_ms, end_ms: endMs });
                      setPlayheadMs(w.start_ms);
                    }
                  });
                }}
              >
                {overlappingAudio.length > 0
                  ? 'Mute just this word (replaces wider flag)'
                  : 'Mute just this word'}
              </button>
            );
          })()}
        </div>
      )}
      {voiceModalOpen && detail && draftRange && (
        <FamilyVoiceRefModal
          sessionId={detail.session.session_id}
          durationMs={detail.session.duration_ms}
          hasSourcePreview={Boolean(detail.session.has_source_preview)}
          words={detail.words}
          targetStartMs={draftRange.start_ms}
          targetEndMs={draftRange.end_ms}
          targetText={activeSuggestions?.flagged_text || activeFinding?.flagged_text || ''}
          replacementText={activeReplacementText || replaceDraft.trim()}
          initialSpans={activeVoiceRefSpans}
          busy={busy}
          onClose={() => setVoiceModalOpen(false)}
          onSave={(spans) => {
            const targetWord = activeReplacementText || replaceDraft.trim();
            setVoiceModalOpen(false);
            if (!targetWord) return;
            commitDraftAction('mute', targetWord, undefined, spans);
          }}
        />
      )}
    </div>
  );
}

export default FamilyEditorView;
