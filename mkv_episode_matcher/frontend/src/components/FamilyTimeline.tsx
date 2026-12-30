import { useEffect, useRef, useState, type PointerEvent as ReactPointerEvent } from 'react';

export interface TimelineWord {
  index: number;
  text: string;
  start_ms: number;
  end_ms: number;
  aligned: boolean;
}

export interface TimelineEdit {
  start_ms: number;
  end_ms: number;
  action: 'mute' | 'skip';
  replacement_text?: string | null;
  voice_ref_spans?: Array<{ start_ms: number; end_ms: number }>;
  transition?: 'cut' | 'dip_to_black' | 'dissolve' | null;
  transition_ms?: number | null;
}

export interface TimelineFinding {
  finding_id: string;
  start_ms: number;
  end_ms: number;
  modality: 'video' | 'audio';
  decision: 'restore' | 'mute' | 'skip' | 'disabled';
  uncertain: boolean;
  replacement_text?: string | null;
}

interface FamilyTimelineProps {
  durationMs: number;
  viewStartMs: number;
  viewEndMs: number;
  words: TimelineWord[];
  effectiveEdits: TimelineEdit[];
  findings?: TimelineFinding[];
  activeFindingId?: string | null;
  selectedFindingIds?: string[];
  draftStartMs: number;
  draftEndMs: number;
  draftLabel: string;
  playheadMs: number | null;
  peaks: number[];
  onChangeDraft: (startMs: number, endMs: number) => void;
  onCommitDraft?: (startMs: number, endMs: number) => void;
  onSeek: (movieMs: number) => void;
  onZoom: (factor: number) => void;
  onPan: (deltaMs: number) => void;
  onFitSelection: () => void;
  onWordActionMenu: (word: TimelineWord, clientX: number, clientY: number) => void;
  onSelectFinding?: (findingId: string) => void;
  onMarqueeSelect?: (startMs: number, endMs: number, findingIds: string[]) => void;
}

type DragState =
  | {
      type: 'start' | 'end';
      originX: number;
      initStart: number;
      initEnd: number;
      lastStart: number;
      lastEnd: number;
      ignoredWords: Set<number>;
      snapped: { wordIndex: number; snappedMs: number; anchorX: number } | null;
    }
  | {
      type: 'move';
      originX: number;
      initStart: number;
      initEnd: number;
      lastStart: number;
      lastEnd: number;
    }
  | {
      type: 'seek';
      originX: number;
      originMs: number;
      currentMs: number;
      isMarquee: boolean;
      allowMarquee: boolean;
    };

const RULER_H = 20;
const WORD_H = 30;
const WAVE_H = 74;
const TOTAL_H = RULER_H + WORD_H + WAVE_H;
const TICK_STEPS_MS = [100, 250, 500, 1000, 2000, 5000, 10000, 15000, 30000];
const MIN_DRAFT_MS = 20;
const SNAP_THRESHOLD_PX = 8;
const UNSNAP_THRESHOLD_PX = 12;

function formatTick(ms: number): string {
  const clamped = Math.max(0, Math.round(ms));
  const hours = Math.floor(clamped / 3_600_000);
  const mins = Math.floor((clamped % 3_600_000) / 60_000);
  const secs = Math.floor((clamped % 60_000) / 1000);
  const tenths = Math.floor((clamped % 1000) / 100);
  if (hours > 0) {
    return `${hours}:${String(mins).padStart(2, '0')}:${String(secs).padStart(2, '0')}`;
  }
  return `${String(mins).padStart(2, '0')}:${String(secs).padStart(2, '0')}.${tenths}`;
}

function FamilyTimeline({
  durationMs,
  viewStartMs,
  viewEndMs,
  words,
  effectiveEdits,
  findings = [],
  activeFindingId = null,
  selectedFindingIds = [],
  draftStartMs,
  draftEndMs,
  draftLabel,
  playheadMs,
  peaks,
  onChangeDraft,
  onCommitDraft,
  onSeek,
  onZoom,
  onPan,
  onFitSelection,
  onWordActionMenu,
  onSelectFinding,
  onMarqueeSelect,
}: FamilyTimelineProps) {
  const trackRef = useRef<HTMLDivElement>(null);
  const canvasRef = useRef<HTMLCanvasElement>(null);
  const dragRef = useRef<DragState | null>(null);
  const lastSnappedRef = useRef<{ edge: 'start' | 'end'; wordIndex: number; snappedMs: number } | null>(null);
  const [width, setWidth] = useState(0);
  const [dragMode, setDragMode] = useState<DragState['type'] | null>(null);
  const [snapGuideMs, setSnapGuideMs] = useState<number | null>(null);
  const [marqueeRange, setMarqueeRange] = useState<{ startMs: number; endMs: number } | null>(null);

  useEffect(() => {
    lastSnappedRef.current = null;
  }, [activeFindingId]);

  const spanMs = Math.max(100, viewEndMs - viewStartMs);
  const toX = (ms: number) => ((ms - viewStartMs) / spanMs) * width;
  const toMs = (x: number) => Math.round(viewStartMs + (Math.max(0, Math.min(width, x)) / Math.max(1, width)) * spanMs);

  useEffect(() => {
    const el = trackRef.current;
    if (!el) return;
    const observer = new ResizeObserver(() => setWidth(el.clientWidth));
    observer.observe(el);
    setWidth(el.clientWidth);
    return () => observer.disconnect();
  }, []);

  useEffect(() => {
    const canvas = canvasRef.current;
    if (!canvas || width <= 0) return;
    const dpr = window.devicePixelRatio || 1;
    canvas.width = Math.round(width * dpr);
    canvas.height = Math.round(WAVE_H * dpr);
    const ctx = canvas.getContext('2d');
    if (!ctx) return;
    ctx.scale(dpr, dpr);
    ctx.clearRect(0, 0, width, WAVE_H);

    // Subtle baseline
    const midY = WAVE_H / 2;
    ctx.fillStyle = 'rgba(15, 23, 42, 0.72)';
    ctx.fillRect(0, 0, width, WAVE_H);
    ctx.strokeStyle = 'rgba(148, 163, 184, 0.25)';
    ctx.beginPath();
    ctx.moveTo(0, midY);
    ctx.lineTo(width, midY);
    ctx.stroke();

    // Waveform amplitude bars
    if (peaks.length > 0) {
      const barW = Math.max(1, width / peaks.length);
      ctx.fillStyle = 'rgba(96, 165, 250, 0.58)';
      for (let i = 0; i < peaks.length; i += 1) {
        const amp = Math.max(1, peaks[i] * (WAVE_H * 0.44));
        const x = (i / peaks.length) * width;
        ctx.fillRect(x, midY - amp, Math.max(1, barW - 0.5), amp * 2);
      }
    }

    // Existing committed edits behind the active draft box
    for (const edit of effectiveEdits) {
      if (edit.end_ms <= viewStartMs || edit.start_ms >= viewEndMs) continue;
      const x0 = Math.max(0, toX(edit.start_ms));
      const x1 = Math.min(width, toX(edit.end_ms));
      ctx.fillStyle =
        edit.action === 'skip'
          ? 'rgba(244, 63, 94, 0.34)'
          : edit.replacement_text
            ? 'rgba(139, 92, 246, 0.36)'
            : 'rgba(251, 191, 36, 0.30)';
      ctx.fillRect(x0, 0, Math.max(2, x1 - x0), WAVE_H);
      ctx.fillStyle =
        edit.action === 'skip'
          ? 'rgba(244, 63, 94, 0.9)'
          : edit.replacement_text
            ? 'rgba(167, 139, 250, 0.95)'
            : 'rgba(251, 191, 36, 0.9)';
      ctx.fillRect(x0, 0, Math.max(2, x1 - x0), 3);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [width, viewStartMs, viewEndMs, peaks, effectiveEdits]);

  const tickStep = TICK_STEPS_MS.find((step) => (step / spanMs) * width >= 68) ?? 30000;
  const firstTick = Math.ceil(viewStartMs / tickStep) * tickStep;
  const ticks: number[] = [];
  for (let t = firstTick; t <= viewEndMs; t += tickStep) {
    ticks.push(t);
  }

  const visibleWords =
    spanMs <= 35_000
      ? words.filter((word) => word.end_ms > viewStartMs && word.start_ms < viewEndMs)
      : [];

  const handleTrackPointerDown = (event: ReactPointerEvent<HTMLDivElement>) => {
    if (event.button !== 0 || !trackRef.current) return;
    const rect = trackRef.current.getBoundingClientRect();
    const movieMs = toMs(event.clientX - rect.left);
    const localY = event.clientY - rect.top;
    const allowMarquee = Boolean(onMarqueeSelect) && localY >= RULER_H;
    dragRef.current = {
      type: 'seek',
      originX: event.clientX,
      originMs: movieMs,
      currentMs: movieMs,
      isMarquee: false,
      allowMarquee,
    };
    setDragMode('seek');
    setMarqueeRange(null);
    trackRef.current.setPointerCapture(event.pointerId);
    onSeek(movieMs);
  };

  const startHandleDrag = (
    event: ReactPointerEvent<HTMLDivElement>,
    type: 'start' | 'end' | 'move',
  ) => {
    event.stopPropagation();
    if (event.button !== 0 || !trackRef.current) return;
    if (type === 'start' || type === 'end') {
      const ignoredWords = new Set<number>();
      const initPos = type === 'start' ? draftStartMs : draftEndMs;
      const lastSnap = lastSnappedRef.current;
      if (lastSnap && lastSnap.edge === type && Math.abs(initPos - lastSnap.snappedMs) <= 5) {
        ignoredWords.add(lastSnap.wordIndex);
        lastSnappedRef.current = null;
      }
      for (const word of visibleWords) {
        if (Math.abs(initPos - word.start_ms) <= 3 || Math.abs(initPos - word.end_ms) <= 3) {
          ignoredWords.add(word.index);
        }
      }
      dragRef.current = {
        type,
        originX: event.clientX,
        initStart: draftStartMs,
        initEnd: draftEndMs,
        lastStart: draftStartMs,
        lastEnd: draftEndMs,
        ignoredWords,
        snapped: null,
      };
    } else {
      dragRef.current = {
        type,
        originX: event.clientX,
        initStart: draftStartMs,
        initEnd: draftEndMs,
        lastStart: draftStartMs,
        lastEnd: draftEndMs,
      };
    }
    setDragMode(type);
    setSnapGuideMs(null);
    trackRef.current.setPointerCapture(event.pointerId);
  };

  const computeSnappedMs = (
    rawMs: number,
    minMs: number,
    maxMs: number,
    clientX: number,
    altKey: boolean,
    drag: Extract<DragState, { type: 'start' | 'end' }>,
  ): number => {
    const clamped = Math.max(minMs, Math.min(maxMs, rawMs));
    if (altKey) {
      drag.snapped = null;
      setSnapGuideMs(null);
      return clamped;
    }
    if (drag.snapped) {
      if (Math.abs(clientX - drag.snapped.anchorX) < UNSNAP_THRESHOLD_PX) {
        setSnapGuideMs(drag.snapped.snappedMs);
        return drag.snapped.snappedMs;
      }
      // User moved past break-away distance: ignore this word for the rest of the drag.
      drag.ignoredWords.add(drag.snapped.wordIndex);
      drag.snapped = null;
      setSnapGuideMs(null);
      return clamped;
    }
    if (visibleWords.length === 0) return clamped;
    const snapThresholdMs = Math.max(25, Math.round((SNAP_THRESHOLD_PX / Math.max(1, width)) * spanMs));
    let best: { wordIndex: number; ms: number; dist: number } | null = null;
    for (const word of visibleWords) {
      if (drag.ignoredWords.has(word.index)) continue;
      for (const edgeMs of [word.start_ms, word.end_ms]) {
        if (edgeMs < minMs || edgeMs > maxMs) continue;
        const dist = Math.abs(clamped - edgeMs);
        if (dist <= snapThresholdMs && (!best || dist < best.dist)) {
          best = { wordIndex: word.index, ms: edgeMs, dist };
        }
      }
    }
    if (best) {
      drag.snapped = { wordIndex: best.wordIndex, snappedMs: best.ms, anchorX: clientX };
      setSnapGuideMs(best.ms);
      return best.ms;
    }
    return clamped;
  };

  const handlePointerMove = (event: ReactPointerEvent<HTMLDivElement>) => {
    const drag = dragRef.current;
    if (!drag || !trackRef.current || width <= 0) return;
    const rect = trackRef.current.getBoundingClientRect();
    if (drag.type === 'seek') {
      const curMs = toMs(event.clientX - rect.left);
      if (drag.allowMarquee && (drag.isMarquee || Math.abs(event.clientX - drag.originX) >= 6)) {
        drag.isMarquee = true;
        drag.currentMs = curMs;
        setMarqueeRange({
          startMs: Math.min(drag.originMs, curMs),
          endMs: Math.max(drag.originMs, curMs),
        });
      } else {
        onSeek(curMs);
      }
      return;
    }
    const deltaMs = Math.round(((event.clientX - drag.originX) / width) * spanMs);
    if (drag.type === 'start') {
      const next = computeSnappedMs(
        drag.initStart + deltaMs,
        0,
        drag.initEnd - MIN_DRAFT_MS,
        event.clientX,
        event.altKey,
        drag,
      );
      drag.lastStart = next;
      drag.lastEnd = drag.initEnd;
      onChangeDraft(next, drag.initEnd);
    } else if (drag.type === 'end') {
      const next = computeSnappedMs(
        drag.initEnd + deltaMs,
        drag.initStart + MIN_DRAFT_MS,
        durationMs,
        event.clientX,
        event.altKey,
        drag,
      );
      drag.lastStart = drag.initStart;
      drag.lastEnd = next;
      onChangeDraft(drag.initStart, next);
    } else {
      const length = drag.initEnd - drag.initStart;
      const nextStart = Math.max(0, Math.min(durationMs - length, drag.initStart + deltaMs));
      drag.lastStart = nextStart;
      drag.lastEnd = nextStart + length;
      onChangeDraft(nextStart, nextStart + length);
    }
  };

  const endDrag = (event: ReactPointerEvent<HTMLDivElement>) => {
    const drag = dragRef.current;
    if (!drag) return;
    dragRef.current = null;
    setDragMode(null);
    setSnapGuideMs(null);
    setMarqueeRange(null);
    if (drag.type === 'start' || drag.type === 'end') {
      lastSnappedRef.current = drag.snapped
        ? { edge: drag.type, wordIndex: drag.snapped.wordIndex, snappedMs: drag.snapped.snappedMs }
        : null;
    }
    if (trackRef.current?.hasPointerCapture(event.pointerId)) {
      trackRef.current.releasePointerCapture(event.pointerId);
    }
    if (drag.type === 'seek' && drag.isMarquee) {
      const selStart = Math.min(drag.originMs, drag.currentMs);
      const selEnd = Math.max(drag.originMs, drag.currentMs);
      const matchedIds = findings
        .filter(
          (item) =>
            item.decision !== 'disabled' &&
            item.decision !== 'restore' &&
            item.end_ms > selStart &&
            item.start_ms < selEnd,
        )
        .map((item) => item.finding_id);
      onMarqueeSelect?.(selStart, selEnd, matchedIds);
      return;
    }
    if (drag.type !== 'seek' && (drag.lastStart !== drag.initStart || drag.lastEnd !== drag.initEnd)) {
      onCommitDraft?.(drag.lastStart, drag.lastEnd);
    }
  };

  const draftX0 = Math.max(-2, toX(draftStartMs));
  const draftX1 = Math.min(width + 2, toX(draftEndMs));
  const draftW = Math.max(12, draftX1 - draftX0);
  const draftVisible = draftEndMs >= viewStartMs && draftStartMs <= viewEndMs;
  const playheadX = playheadMs !== null ? toX(playheadMs) : null;
  const snapGuideX = snapGuideMs !== null ? toX(snapGuideMs) : null;

  return (
    <div className="flex flex-col gap-1.5 select-none">
      <div className="flex flex-wrap items-center justify-between gap-2 text-xs text-[var(--text-muted)]">
        <div className="flex items-center gap-2">
          <span className="font-medium text-cyan-200">{draftLabel}</span>
          <span>Click A/V or drag waveform to multi-select (Del removes) · Drag cyan edges (snaps once/word, auto-saves) · Space plays selection</span>
        </div>
        <div className="flex items-center gap-1">
          <button type="button" className="px-2 py-0.5 rounded bg-[var(--bg-tertiary)] hover:bg-slate-600 text-white" onClick={() => onPan(-Math.round(spanMs * 0.4))}>← Pan</button>
          <button type="button" className="px-2 py-0.5 rounded bg-[var(--bg-tertiary)] hover:bg-slate-600 text-white" onClick={() => onPan(Math.round(spanMs * 0.4))}>Pan →</button>
          <button type="button" className="px-2 py-0.5 rounded bg-[var(--bg-tertiary)] hover:bg-slate-600 text-white" onClick={() => onZoom(0.6)}>Zoom +</button>
          <button type="button" className="px-2 py-0.5 rounded bg-[var(--bg-tertiary)] hover:bg-slate-600 text-white" onClick={() => onZoom(1.6)}>Zoom −</button>
          <button type="button" className="px-2 py-0.5 rounded bg-[var(--bg-tertiary)] hover:bg-slate-600 text-white" onClick={onFitSelection}>Fit</button>
        </div>
      </div>

      <div
        ref={trackRef}
        style={{ height: `${TOTAL_H}px` }}
        onPointerDown={handleTrackPointerDown}
        onPointerMove={handlePointerMove}
        onPointerUp={endDrag}
        onPointerCancel={endDrag}
        onWheel={(event) => {
          event.preventDefault();
          onZoom(event.deltaY < 0 ? 0.78 : 1.28);
        }}
        className="relative w-full rounded-lg border border-[var(--border-color)] bg-slate-950/90 overflow-hidden cursor-crosshair touch-none"
      >
        {/* Time ruler */}
        <div style={{ height: `${RULER_H}px` }} className="relative border-b border-slate-800 bg-slate-900/90">
          {ticks.map((tick) => (
            <div key={tick} style={{ left: `${toX(tick)}px` }} className="absolute top-0 bottom-0 flex items-end">
              <div className="w-px h-2 bg-slate-600" />
              <span className="ml-1 mb-0.5 font-mono text-[10px] text-slate-400 whitespace-nowrap">
                {formatTick(tick)}
              </span>
            </div>
          ))}
        </div>

        {/* Word chips lane */}
        <div style={{ height: `${WORD_H}px` }} className="relative border-b border-slate-800 bg-slate-900/60 overflow-hidden">
          {visibleWords.map((word) => {
            const x0 = Math.max(0, toX(word.start_ms));
            const x1 = Math.min(width, toX(word.end_ms));
            const w = Math.max(8, x1 - x0);
            const inDraft = word.end_ms > draftStartMs && word.start_ms < draftEndMs;
            return (
              <button
                key={word.index}
                type="button"
                title={`${word.text} (${formatTick(word.start_ms)}–${formatTick(word.end_ms)}) · Click to seek · Ctrl+Click for options`}
                onPointerDown={(e) => e.stopPropagation()}
                onClick={(e) => {
                  e.stopPropagation();
                  e.currentTarget.blur();
                  if (e.ctrlKey || e.metaKey) {
                    onWordActionMenu(word, e.clientX, e.clientY);
                  } else {
                    onSeek(word.start_ms);
                  }
                }}
                onContextMenu={(e) => {
                  e.preventDefault();
                  e.stopPropagation();
                  onWordActionMenu(word, e.clientX, e.clientY);
                }}
                style={{ left: `${x0}px`, width: `${w}px` }}
                className={`absolute top-1 bottom-1 px-1 rounded text-[10px] leading-none truncate text-left border transition ${
                  inDraft
                    ? 'bg-cyan-500/35 border-cyan-300 text-white'
                    : 'bg-slate-800/90 border-slate-700 text-slate-200 hover:bg-slate-700'
                } ${!word.aligned ? 'border-dashed' : ''}`}
              >
                {word.text}
              </button>
            );
          })}
          {visibleWords.length === 0 && (
            <div className="h-full flex items-center px-2 text-[10px] text-slate-500">
              {spanMs > 35_000 ? 'Zoom in to see word chips' : 'No recognized words in this window'}
            </div>
          )}
        </div>

        {/* Waveform lane */}
        <div style={{ height: `${WAVE_H}px` }} className="relative">
          <canvas ref={canvasRef} style={{ width: '100%', height: `${WAVE_H}px` }} className="block" />

          {/* Modality indicator bars along top edge */}
          {findings
            .filter(
              (item) =>
                item.decision !== 'disabled' &&
                (item.decision !== 'restore' || item.finding_id === activeFindingId) &&
                item.end_ms > viewStartMs &&
                item.start_ms < viewEndMs,
            )
            .map((item) => {
              const x0 = Math.max(0, toX(item.start_ms));
              const x1 = Math.min(width, toX(item.end_ms));
              const w = Math.max(4, x1 - x0);
              const isMultiSelected = selectedFindingIds.includes(item.finding_id);
              const inMarquee =
                marqueeRange !== null &&
                item.decision !== 'restore' &&
                item.end_ms > marqueeRange.startMs &&
                item.start_ms < marqueeRange.endMs;
              const willSwallow =
                item.finding_id !== activeFindingId &&
                item.start_ms >= draftStartMs &&
                item.end_ms <= draftEndMs;
              const isReplaced =
                item.modality === 'audio' &&
                item.decision === 'mute' &&
                Boolean(item.replacement_text);
              const barClass =
                item.modality === 'video'
                  ? 'bg-fuchsia-500/85 text-white'
                  : item.decision === 'restore'
                    ? 'bg-sky-400/80 text-slate-950'
                    : isReplaced
                      ? 'bg-violet-500/90 text-white'
                      : 'bg-amber-400/85 text-slate-950';
              return (
                <button
                  key={item.finding_id}
                  type="button"
                  title={
                    isReplaced
                      ? `REPLACE → "${item.replacement_text}" (${formatTick(item.start_ms)}–${formatTick(item.end_ms)}) — click to select`
                      : `${item.modality.toUpperCase()} (${formatTick(item.start_ms)}–${formatTick(item.end_ms)}) — click to select`
                  }
                  onPointerDown={(e) => e.stopPropagation()}
                  onClick={(e) => {
                    e.stopPropagation();
                    e.currentTarget.blur();
                    onSelectFinding?.(item.finding_id);
                  }}
                  style={{ left: `${x0}px`, width: `${w}px` }}
                  className={`absolute top-0 z-20 h-4 rounded-b-sm flex items-center justify-center px-1 truncate text-[9px] font-bold leading-none transition hover:brightness-125 ${
                    onSelectFinding ? 'cursor-pointer' : 'pointer-events-none'
                  } ${barClass} ${
                    inMarquee || isMultiSelected
                      ? 'ring-2 ring-white brightness-125 shadow-md'
                      : willSwallow
                        ? 'ring-1 ring-white shadow'
                        : ''
                  }`}
                >
                  {isReplaced
                    ? w >= 56
                      ? `R · ${item.replacement_text}`
                      : w >= 16
                        ? 'R'
                        : null
                    : w >= 16
                      ? item.modality === 'video'
                        ? 'V'
                        : 'A'
                      : null}
                </button>
              );
            })}

          {/* Active marquee drag overlay */}
          {marqueeRange && marqueeRange.endMs > marqueeRange.startMs && (
            <div
              style={{
                left: `${Math.max(0, toX(marqueeRange.startMs))}px`,
                width: `${Math.max(2, Math.min(width, toX(marqueeRange.endMs)) - Math.max(0, toX(marqueeRange.startMs)))}px`,
              }}
              className="pointer-events-none absolute top-0 bottom-0 z-30 border-2 border-indigo-300 bg-indigo-400/25"
            />
          )}

          {/* Active draggable selection overlay */}
          {draftVisible && (
            <div
              style={{ left: `${draftX0}px`, width: `${draftW}px` }}
              onPointerDown={(e) => startHandleDrag(e, 'move')}
              className={`absolute top-0 bottom-0 z-10 border-2 border-cyan-300 bg-cyan-400/15 ${
                dragMode === 'move' ? 'cursor-grabbing' : 'cursor-grab'
              }`}
            >
              <div
                onPointerDown={(e) => startHandleDrag(e, 'start')}
                title="Drag left edge to trim start"
                className="absolute -left-1.5 top-0 bottom-0 z-30 w-3 bg-cyan-300/90 hover:bg-white rounded-l cursor-ew-resize flex items-center justify-center"
              >
                <div className="w-0.5 h-6 bg-slate-900/70 rounded" />
              </div>
              <div
                onPointerDown={(e) => startHandleDrag(e, 'end')}
                title="Drag right edge to trim end"
                className="absolute -right-1.5 top-0 bottom-0 z-30 w-3 bg-cyan-300/90 hover:bg-white rounded-r cursor-ew-resize flex items-center justify-center"
              >
                <div className="w-0.5 h-6 bg-slate-900/70 rounded" />
              </div>
            </div>
          )}
        </div>

        {/* Snap guide line */}
        {snapGuideX !== null && snapGuideX >= 0 && snapGuideX <= width && (
          <div
            style={{ left: `${snapGuideX}px` }}
            className="pointer-events-none absolute top-[20px] bottom-0 z-40 w-px bg-cyan-200 shadow-[0_0_8px_rgba(34,211,238,1)]"
          />
        )}

        {/* Playhead needle */}
        {playheadX !== null && playheadX >= 0 && playheadX <= width && (
          <div
            style={{ left: `${playheadX}px` }}
            className="pointer-events-none absolute top-0 bottom-0 w-0.5 bg-white shadow-[0_0_6px_rgba(34,211,238,0.9)]"
          />
        )}
      </div>
    </div>
  );
}

export default FamilyTimeline;
