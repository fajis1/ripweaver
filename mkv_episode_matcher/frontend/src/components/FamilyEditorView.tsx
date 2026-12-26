import { useEffect, useMemo, useState } from 'react';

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
}

interface WordItem {
  index: number;
  text: string;
  start_ms: number;
  end_ms: number;
  aligned: boolean;
}

interface FindingItem {
  finding_id: string;
  category: 'sexual_dialogue' | 'profanity' | 'sexual_scene';
  tier: string | null;
  recommended_action: 'mute' | 'skip';
  start_ms: number;
  end_ms: number;
  uncertain: boolean;
  decision: 'restore' | 'mute' | 'skip' | 'disabled';
  effective_start_ms: number;
  effective_end_ms: number;
  effective_action: 'mute' | 'skip' | null;
  overridden: boolean;
  manual: boolean;
}

interface EffectiveEdit {
  start_ms: number;
  end_ms: number;
  action: 'mute' | 'skip';
}

interface SessionDetail {
  session: FamilySessionSummary;
  words: WordItem[];
  findings: FindingItem[];
  effective_edits: EffectiveEdit[];
}

const WINDOW_SIZE = 200;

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
  const parts = clean.split(':').map((p) => Number(p));
  if (parts.some((n) => !Number.isFinite(n) || n < 0)) return null;
  if (parts.length === 1) return Math.round(parts[0] * 1000);
  if (parts.length === 2) return Math.round((parts[0] * 60 + parts[1]) * 1000);
  if (parts.length === 3) return Math.round((parts[0] * 3600 + parts[1] * 60 + parts[2]) * 1000);
  return null;
}

function FamilyEditorView() {
  const [sessions, setSessions] = useState<FamilySessionSummary[]>([]);
  const [activeId, setActiveId] = useState<string>('');
  const [detail, setDetail] = useState<SessionDetail | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [showOpen, setShowOpen] = useState(false);

  const [openLabel, setOpenLabel] = useState('');
  const [openWords, setOpenWords] = useState('');
  const [openEvidence, setOpenEvidence] = useState('');
  const [openMetadata, setOpenMetadata] = useState('');
  const [openSource, setOpenSource] = useState('');

  const [sortMode, setSortMode] = useState<'uncertain' | 'timeline'>('uncertain');
  const [filterMode, setFilterMode] = useState<'all' | 'uncertain' | 'sexual' | 'profanity' | 'restored'>('all');
  const [activeFindingId, setActiveFindingId] = useState<string | null>(null);

  const [previewRange, setPreviewRange] = useState<{ start: number; end: number } | null>(null);
  const [previewMode, setPreviewMode] = useState<'original' | 'edited'>('edited');

  const [wordOffset, setWordOffset] = useState(0);
  const [wordSearch, setWordSearch] = useState('');
  const [jumpInput, setJumpInput] = useState('');
  const [selAnchor, setSelAnchor] = useState<number | null>(null);
  const [selEnd, setSelEnd] = useState<number | null>(null);

  const [manualStart, setManualStart] = useState('');
  const [manualEnd, setManualEnd] = useState('');
  const [manualCategory, setManualCategory] = useState<'sexual_dialogue' | 'profanity' | 'sexual_scene'>('sexual_dialogue');
  const [manualAction, setManualAction] = useState<'mute' | 'skip'>('mute');

  const loadSessions = async (selectId?: string) => {
    try {
      const res = await fetch('/family/sessions');
      if (!res.ok) throw new Error('Could not load Family review sessions.');
      const data = await res.json();
      const rows: FamilySessionSummary[] = data.sessions ?? [];
      setSessions(rows);
      const nextId = selectId || activeId || rows[0]?.session_id || '';
      if (nextId && rows.some((r) => r.session_id === nextId)) {
        setActiveId(nextId);
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Could not load sessions.');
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
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Could not load review details.');
    } finally {
      setBusy(false);
    }
  };

  useEffect(() => {
    void loadSessions();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  useEffect(() => {
    if (activeId) void loadDetail(activeId);
  }, [activeId]);

  const applyRevision = async (body: Record<string, unknown>) => {
    if (!activeId) return;
    setBusy(true);
    setError(null);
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
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Edit failed.');
    } finally {
      setBusy(false);
    }
  };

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

  const focusMs = (startMs: number, endMs: number, fid?: string) => {
    if (!detail) return;
    if (fid) setActiveFindingId(fid);
    const clipStart = Math.max(0, startMs - 4000);
    const clipEnd = Math.min(detail.session.duration_ms, Math.max(endMs + 4000, clipStart + 4000));
    setPreviewRange({ start: clipStart, end: clipEnd });
    if (detail.words.length > 0) {
      const idx = detail.words.findIndex((w) => w.end_ms >= startMs);
      if (idx >= 0) {
        setWordOffset(Math.max(0, idx - 30));
      }
    }
  };

  const filteredFindings = useMemo(() => {
    if (!detail) return [];
    const rows = detail.findings.filter((row) => {
      if (filterMode === 'uncertain') return row.uncertain;
      if (filterMode === 'sexual') return row.category === 'sexual_dialogue' || row.category === 'sexual_scene';
      if (filterMode === 'profanity') return row.category === 'profanity';
      if (filterMode === 'restored') return row.decision === 'restore';
      return true;
    });
    return [...rows].sort((a, b) => {
      if (sortMode === 'uncertain' && a.uncertain !== b.uncertain) {
        return a.uncertain ? -1 : 1;
      }
      return a.start_ms - b.start_ms;
    });
  }, [detail, filterMode, sortMode]);

  const navigateFinding = (direction: 'prev' | 'next' | 'next-uncertain') => {
    if (filteredFindings.length === 0) return;
    const currentIndex = filteredFindings.findIndex((f) => f.finding_id === activeFindingId);
    let target: FindingItem | undefined;
    if (direction === 'prev') {
      const idx = currentIndex <= 0 ? filteredFindings.length - 1 : currentIndex - 1;
      target = filteredFindings[idx];
    } else if (direction === 'next') {
      const idx = currentIndex < 0 || currentIndex >= filteredFindings.length - 1 ? 0 : currentIndex + 1;
      target = filteredFindings[idx];
    } else {
      const ordered = [
        ...filteredFindings.slice(Math.max(0, currentIndex + 1)),
        ...filteredFindings.slice(0, Math.max(0, currentIndex + 1)),
      ];
      target = ordered.find((f) => f.uncertain);
    }
    if (target) focusMs(target.effective_start_ms, target.effective_end_ms, target.finding_id);
  };

  const visibleWords = useMemo(() => {
    if (!detail) return [];
    const query = wordSearch.trim().toLowerCase();
    if (query) {
      return detail.words.filter((w) => w.text.toLowerCase().includes(query)).slice(0, WINDOW_SIZE);
    }
    return detail.words.slice(wordOffset, wordOffset + WINDOW_SIZE);
  }, [detail, wordOffset, wordSearch]);

  const wordStatus = (word: WordItem): 'mute' | 'skip' | null => {
    if (!detail) return null;
    let state: 'mute' | 'skip' | null = null;
    for (const edit of detail.effective_edits) {
      if (word.end_ms > edit.start_ms && word.start_ms < edit.end_ms) {
        if (edit.action === 'skip') return 'skip';
        state = 'mute';
      }
    }
    return state;
  };

  const selectedRange = useMemo(() => {
    if (!detail || selAnchor === null) return null;
    const lo = Math.min(selAnchor, selEnd ?? selAnchor);
    const hi = Math.max(selAnchor, selEnd ?? selAnchor);
    const first = detail.words[lo];
    const last = detail.words[hi];
    if (!first || !last) return null;
    return {
      lo,
      hi,
      start_ms: first.start_ms,
      end_ms: Math.max(first.start_ms + 1, last.end_ms),
    };
  }, [detail, selAnchor, selEnd]);

  const previewUrl =
    detail && detail.session.has_source_preview && previewRange
      ? `/family/sessions/${encodeURIComponent(detail.session.session_id)}/preview?start_ms=${previewRange.start}&end_ms=${previewRange.end}&mode=${previewMode}&rev=${detail.session.revision_sha256.slice(0, 8)}`
      : null;

  const handleJump = () => {
    if (!detail) return;
    const ms = parseTimeInput(jumpInput);
    if (ms === null) return;
    setWordSearch('');
    focusMs(ms, Math.min(detail.session.duration_ms, ms + 2000));
  };

  const handleManualAdd = () => {
    const start = parseTimeInput(manualStart);
    const end = parseTimeInput(manualEnd);
    if (start === null || end === null || end <= start) {
      setError('Enter valid start and end timestamps (MM:SS.mmm).');
      return;
    }
    void applyRevision({
      op: 'add_manual',
      category: manualCategory,
      action: manualAction,
      start_ms: start,
      end_ms: end,
      uncertain: false,
    });
    setManualStart('');
    setManualEnd('');
  };

  return (
    <div className="h-full flex flex-col gap-4 overflow-hidden">
      <div className="flex flex-wrap items-center justify-between gap-3 flex-shrink-0">
        <div>
          <h2 className="text-3xl font-bold heading-gradient">Family Review</h2>
          <p className="text-xs text-[var(--text-muted)]">
            Review AI findings, click words to mute or cut, and preview edits before rendering.
          </p>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <select
            className="input text-sm"
            value={activeId}
            onChange={(e) => setActiveId(e.target.value)}
            aria-label="Family review session"
          >
            {sessions.length === 0 && <option value="">No sessions opened</option>}
            {sessions.map((s) => (
              <option key={s.session_id} value={s.session_id}>
                {s.label} (v{s.revision_version})
              </option>
            ))}
          </select>
          <button className="btn btn-secondary text-sm" onClick={() => setShowOpen((v) => !v)}>
            {showOpen ? 'Close Form' : 'Open Local Scan…'}
          </button>
          {detail && (
            <button
              className="btn btn-secondary text-sm"
              disabled={!detail.session.can_undo || busy}
              onClick={() => void applyRevision({ op: 'undo' })}
            >
              Undo
            </button>
          )}
        </div>
      </div>

      {error && (
        <div className="p-3 rounded-lg bg-red-500/10 border border-red-500/30 text-sm text-red-200 flex-shrink-0">
          {error}
        </div>
      )}

      {showOpen && (
        <form
          onSubmit={handleOpenSession}
          className="p-4 rounded-xl bg-[var(--bg-secondary)]/70 border border-[var(--border-color)] grid grid-cols-1 md:grid-cols-2 gap-3 flex-shrink-0"
        >
          <input className="input text-sm" placeholder="Label (e.g. Transformers 2007 Pilot)" value={openLabel} onChange={(e) => setOpenLabel(e.target.value)} required />
          <input className="input text-sm" placeholder="Word timeline JSON path (words.private.json)" value={openWords} onChange={(e) => setOpenWords(e.target.value)} required />
          <input className="input text-sm" placeholder="Evidence JSON path (bonsai27b-dialogue-refined.json)" value={openEvidence} onChange={(e) => setOpenEvidence(e.target.value)} required />
          <input className="input text-sm" placeholder="Optional tier metadata JSON path (bonsai27b-adjudication.safe.json)" value={openMetadata} onChange={(e) => setOpenMetadata(e.target.value)} />
          <input className="input text-sm md:col-span-2" placeholder="Optional source MKV path for live before/after clip preview" value={openSource} onChange={(e) => setOpenSource(e.target.value)} />
          <div className="md:col-span-2 flex justify-end gap-2">
            <button type="button" className="btn btn-secondary text-sm" onClick={() => setShowOpen(false)}>Cancel</button>
            <button type="submit" className="btn btn-primary text-sm" disabled={busy}>Open Session</button>
          </div>
        </form>
      )}

      {!detail ? (
        <div className="flex-1 flex items-center justify-center rounded-xl border border-[var(--border-color)] bg-[var(--bg-secondary)]/40 text-sm text-[var(--text-muted)]">
          Open a local Family scan above to review AI edits and adjust word boundaries.
        </div>
      ) : (
        <>
          <div className="flex flex-wrap items-center gap-3 p-3 rounded-xl bg-[var(--bg-secondary)]/60 border border-[var(--border-color)] text-xs flex-shrink-0">
            <span className="font-semibold text-white">Rev v{detail.session.revision_version}</span>
            <span className="font-mono text-[var(--text-muted)]">{detail.session.revision_sha256.slice(0, 10)}</span>
            <span className="text-amber-300">{detail.session.mute_count} mutes ({(detail.session.total_muted_ms / 1000).toFixed(1)}s)</span>
            <span className="text-rose-300">{detail.session.skip_count} skips ({(detail.session.total_removed_ms / 1000).toFixed(1)}s)</span>
            <span className="text-sky-300">{detail.session.uncertain_count} uncertain</span>
            <label className="flex items-center gap-1.5 ml-2 cursor-pointer">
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
          </div>

          <div className="p-3 rounded-xl bg-[var(--bg-secondary)]/60 border border-[var(--border-color)] flex flex-col gap-2 flex-shrink-0">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="flex items-center gap-2">
                <button className="btn btn-secondary text-xs" onClick={() => navigateFinding('prev')}>Prev</button>
                <button className="btn btn-secondary text-xs" onClick={() => navigateFinding('next')}>Next</button>
                <button className="btn btn-secondary text-xs" onClick={() => navigateFinding('next-uncertain')}>Next Uncertain</button>
                {previewRange && (
                  <span className="font-mono text-xs text-[var(--text-muted)]">
                    Clip {formatMs(previewRange.start)} – {formatMs(previewRange.end)}
                  </span>
                )}
              </div>
              <div className="flex items-center gap-2">
                <button
                  className={`px-2.5 py-1 rounded text-xs font-medium ${previewMode === 'original' ? 'bg-blue-500/30 text-blue-200 border border-blue-400/50' : 'bg-[var(--bg-tertiary)] text-[var(--text-muted)]'}`}
                  onClick={() => setPreviewMode('original')}
                >
                  Original
                </button>
                <button
                  className={`px-2.5 py-1 rounded text-xs font-medium ${previewMode === 'edited' ? 'bg-emerald-500/30 text-emerald-200 border border-emerald-400/50' : 'bg-[var(--bg-tertiary)] text-[var(--text-muted)]'}`}
                  onClick={() => setPreviewMode('edited')}
                >
                  Edited
                </button>
              </div>
            </div>
            <div className="relative h-5 rounded bg-[var(--bg-tertiary)] overflow-hidden">
              {detail.effective_edits.map((edit, idx) => {
                const left = (edit.start_ms / detail.session.duration_ms) * 100;
                const width = Math.max(0.4, ((edit.end_ms - edit.start_ms) / detail.session.duration_ms) * 100);
                return (
                  <button
                    key={`${edit.start_ms}-${idx}`}
                    type="button"
                    title={`${edit.action} ${formatMs(edit.start_ms)}–${formatMs(edit.end_ms)}`}
                    onClick={() => focusMs(edit.start_ms, edit.end_ms)}
                    style={{ left: `${left}%`, width: `${width}%` }}
                    className={`absolute top-0 bottom-0 ${edit.action === 'skip' ? 'bg-rose-500/85' : 'bg-amber-400/85'}`}
                  />
                );
              })}
            </div>
            {previewUrl ? (
              <video key={previewUrl} controls src={previewUrl} className="w-full max-h-56 rounded-lg bg-black" />
            ) : (
              <div className="text-xs text-[var(--text-muted)]">
                {detail.session.has_source_preview
                  ? 'Select a finding, timeline marker, or word range to load a native FFmpeg preview clip.'
                  : 'Attach a source MKV path when opening the session to enable live before/after clip preview.'}
              </div>
            )}
          </div>

          <div className="flex-1 min-h-0 grid grid-cols-1 lg:grid-cols-2 gap-4 overflow-hidden">
            <div className="flex flex-col min-h-0 rounded-xl border border-[var(--border-color)] bg-[var(--bg-secondary)]/40 overflow-hidden">
              <div className="p-3 border-b border-[var(--border-color)] flex flex-wrap items-center justify-between gap-2 text-xs">
                <div className="flex items-center gap-1.5">
                  <span className="font-semibold text-white">What was filtered?</span>
                  <span className="text-[var(--text-muted)]">({filteredFindings.length})</span>
                </div>
                <div className="flex flex-wrap gap-1">
                  {(['all', 'uncertain', 'sexual', 'profanity', 'restored'] as const).map((mode) => (
                    <button
                      key={mode}
                      onClick={() => setFilterMode(mode)}
                      className={`px-2 py-0.5 rounded capitalize ${filterMode === mode ? 'bg-indigo-500/40 text-white' : 'bg-[var(--bg-tertiary)] text-[var(--text-muted)]'}`}
                    >
                      {mode}
                    </button>
                  ))}
                  <button
                    onClick={() => setSortMode((s) => (s === 'uncertain' ? 'timeline' : 'uncertain'))}
                    className="px-2 py-0.5 rounded bg-[var(--bg-tertiary)] text-blue-300"
                  >
                    Sort: {sortMode}
                  </button>
                </div>
              </div>
              <div className="flex-1 overflow-y-auto p-3 space-y-2">
                {filteredFindings.map((row) => (
                  <div
                    key={row.finding_id}
                    className={`p-3 rounded-lg border text-xs ${activeFindingId === row.finding_id ? 'border-indigo-400 bg-indigo-500/10' : 'border-[var(--border-color)] bg-[var(--bg-tertiary)]/30'}`}
                  >
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <button
                        type="button"
                        onClick={() => focusMs(row.effective_start_ms, row.effective_end_ms, row.finding_id)}
                        className="font-mono text-white hover:underline"
                      >
                        {formatMs(row.effective_start_ms)} – {formatMs(row.effective_end_ms)}
                      </button>
                      <span className="text-[var(--text-muted)]">{((row.effective_end_ms - row.effective_start_ms) / 1000).toFixed(2)}s</span>
                    </div>
                    <div className="flex flex-wrap items-center gap-1.5 mt-1.5">
                      <span className="px-1.5 py-0.5 rounded bg-slate-700/70 text-slate-200">{row.tier ?? row.category}</span>
                      {row.uncertain && <span className="px-1.5 py-0.5 rounded bg-sky-500/20 text-sky-300">uncertain</span>}
                      <span className={`px-1.5 py-0.5 rounded font-semibold uppercase ${row.decision === 'skip' ? 'bg-rose-500/25 text-rose-200' : row.decision === 'mute' ? 'bg-amber-500/25 text-amber-200' : 'bg-zinc-600/30 text-zinc-300'}`}>
                        {row.decision}
                      </span>
                    </div>
                    {row.decision !== 'disabled' && (
                      <div className="flex flex-wrap items-center gap-1.5 mt-2">
                        <button className="px-2 py-0.5 rounded bg-zinc-700 hover:bg-zinc-600 text-white" disabled={busy} onClick={() => void applyRevision({ op: 'override', finding_id: row.finding_id, decision: 'restore' })}>Restore</button>
                        <button className="px-2 py-0.5 rounded bg-amber-600/70 hover:bg-amber-600 text-white" disabled={busy} onClick={() => void applyRevision({ op: 'override', finding_id: row.finding_id, decision: 'mute' })}>Mute</button>
                        <button className="px-2 py-0.5 rounded bg-rose-600/70 hover:bg-rose-600 text-white" disabled={busy} onClick={() => void applyRevision({ op: 'override', finding_id: row.finding_id, decision: 'skip' })}>Skip</button>
                        <span className="text-[var(--text-muted)] ml-1">Start:</span>
                        <button className="px-1.5 py-0.5 rounded bg-[var(--bg-tertiary)]" disabled={busy} onClick={() => void applyRevision({ op: 'override', finding_id: row.finding_id, decision: row.decision === 'restore' ? row.recommended_action : row.decision, start_ms: Math.max(0, row.effective_start_ms - 100), end_ms: row.effective_end_ms })}>-100</button>
                        <button className="px-1.5 py-0.5 rounded bg-[var(--bg-tertiary)]" disabled={busy} onClick={() => void applyRevision({ op: 'override', finding_id: row.finding_id, decision: row.decision === 'restore' ? row.recommended_action : row.decision, start_ms: Math.min(row.effective_end_ms - 10, row.effective_start_ms + 100), end_ms: row.effective_end_ms })}>+100</button>
                        <span className="text-[var(--text-muted)] ml-1">End:</span>
                        <button className="px-1.5 py-0.5 rounded bg-[var(--bg-tertiary)]" disabled={busy} onClick={() => void applyRevision({ op: 'override', finding_id: row.finding_id, decision: row.decision === 'restore' ? row.recommended_action : row.decision, start_ms: row.effective_start_ms, end_ms: Math.max(row.effective_start_ms + 10, row.effective_end_ms - 100) })}>-100</button>
                        <button className="px-1.5 py-0.5 rounded bg-[var(--bg-tertiary)]" disabled={busy} onClick={() => void applyRevision({ op: 'override', finding_id: row.finding_id, decision: row.decision === 'restore' ? row.recommended_action : row.decision, start_ms: row.effective_start_ms, end_ms: Math.min(detail.session.duration_ms, row.effective_end_ms + 100) })}>+100</button>
                      </div>
                    )}
                  </div>
                ))}
              </div>
            </div>

            <div className="flex flex-col min-h-0 rounded-xl border border-[var(--border-color)] bg-[var(--bg-secondary)]/40 overflow-hidden">
              <div className="p-3 border-b border-[var(--border-color)] flex flex-wrap items-center gap-2 text-xs">
                <input className="input text-xs flex-1 min-w-[120px]" placeholder="Search words…" value={wordSearch} onChange={(e) => setWordSearch(e.target.value)} />
                <input className="input text-xs w-24 font-mono" placeholder="MM:SS" value={jumpInput} onChange={(e) => setJumpInput(e.target.value)} />
                <button className="btn btn-secondary text-xs" onClick={handleJump}>Jump</button>
                <button className="btn btn-secondary text-xs" onClick={() => setWordOffset((o) => Math.max(0, o - WINDOW_SIZE))}>←</button>
                <button className="btn btn-secondary text-xs" onClick={() => setWordOffset((o) => Math.min(Math.max(0, detail.words.length - WINDOW_SIZE), o + WINDOW_SIZE))}>→</button>
              </div>
              {selectedRange && (
                <div className="px-3 py-2 bg-indigo-500/15 border-b border-indigo-400/30 flex flex-wrap items-center gap-2 text-xs">
                  <span className="font-mono text-indigo-200">{formatMs(selectedRange.start_ms)} – {formatMs(selectedRange.end_ms)}</span>
                  <button className="px-2 py-0.5 rounded bg-amber-600/80 text-white" disabled={busy} onClick={() => void applyRevision({ op: 'add_manual', category: 'sexual_dialogue', action: 'mute', start_ms: selectedRange.start_ms, end_ms: selectedRange.end_ms })}>Mute Selection</button>
                  <button className="px-2 py-0.5 rounded bg-rose-600/80 text-white" disabled={busy} onClick={() => void applyRevision({ op: 'add_manual', category: 'sexual_dialogue', action: 'skip', start_ms: selectedRange.start_ms, end_ms: selectedRange.end_ms })}>Skip Selection</button>
                  <button className="px-2 py-0.5 rounded bg-zinc-700 text-white" disabled={busy} onClick={() => void applyRevision({ op: 'restore_range', start_ms: selectedRange.start_ms, end_ms: selectedRange.end_ms })}>Restore Range</button>
                  <button className="px-2 py-0.5 rounded bg-blue-600/70 text-white" onClick={() => focusMs(selectedRange.start_ms, selectedRange.end_ms)}>Preview</button>
                </div>
              )}
              <div className="flex-1 overflow-y-auto p-3 leading-relaxed text-sm flex flex-wrap content-start gap-1">
                {visibleWords.map((word) => {
                  const state = wordStatus(word);
                  const selected = selectedRange && word.index >= selectedRange.lo && word.index <= selectedRange.hi;
                  return (
                    <button
                      key={word.index}
                      type="button"
                      title={`${formatMs(word.start_ms)}–${formatMs(word.end_ms)}${word.aligned ? ' (Nyra)' : ' (approx)'}`}
                      onClick={(e) => {
                        if (e.shiftKey && selAnchor !== null) {
                          setSelEnd(word.index);
                        } else {
                          setSelAnchor(word.index);
                          setSelEnd(word.index);
                        }
                        if (!wordSearch) focusMs(word.start_ms, word.end_ms);
                      }}
                      className={`px-1 rounded transition ${
                        selected
                          ? 'ring-2 ring-indigo-400 bg-indigo-500/30 text-white'
                          : state === 'skip'
                            ? 'bg-rose-500/30 text-rose-100 line-through'
                            : state === 'mute'
                              ? 'bg-amber-400/25 text-amber-100'
                              : 'hover:bg-[var(--bg-tertiary)] text-[var(--text-primary)]'
                      } ${!word.aligned ? 'border-b border-dashed border-zinc-500/60' : ''}`}
                    >
                      {word.text}
                    </button>
                  );
                })}
              </div>
              <div className="p-2.5 border-t border-[var(--border-color)] flex flex-wrap items-center gap-1.5 text-xs">
                <input className="input text-xs w-24 font-mono" placeholder="Start" value={manualStart} onChange={(e) => setManualStart(e.target.value)} />
                <input className="input text-xs w-24 font-mono" placeholder="End" value={manualEnd} onChange={(e) => setManualEnd(e.target.value)} />
                <select className="input text-xs" value={manualCategory} onChange={(e) => setManualCategory(e.target.value as 'sexual_dialogue' | 'profanity' | 'sexual_scene')}>
                  <option value="sexual_dialogue">Sexual dialogue</option>
                  <option value="sexual_scene">Sexual scene</option>
                  <option value="profanity">Profanity</option>
                </select>
                <select className="input text-xs" value={manualAction} onChange={(e) => setManualAction(e.target.value as 'mute' | 'skip')}>
                  <option value="mute">Mute</option>
                  <option value="skip">Skip</option>
                </select>
                <button className="btn btn-primary text-xs" disabled={busy} onClick={handleManualAdd}>Add Cut</button>
              </div>
            </div>
          </div>
        </>
      )}
    </div>
  );
}

export default FamilyEditorView;
