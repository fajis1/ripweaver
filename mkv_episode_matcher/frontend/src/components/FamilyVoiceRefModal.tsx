import { useEffect, useMemo, useRef, useState } from 'react';
import type { TimelineWord } from './FamilyTimeline';

export interface VoiceRefSpan {
  start_ms: number;
  end_ms: number;
}

interface FamilyVoiceRefModalProps {
  sessionId: string;
  durationMs: number;
  hasSourcePreview: boolean;
  words: TimelineWord[];
  targetStartMs: number;
  targetEndMs: number;
  targetText: string;
  replacementText: string;
  initialSpans: VoiceRefSpan[];
  busy?: boolean;
  onClose: () => void;
  onSave: (spans: VoiceRefSpan[]) => void;
}

interface DialogueLine {
  key: string;
  start_ms: number;
  end_ms: number;
  words: TimelineWord[];
  selectableWords: TimelineWord[];
}

const CONTEXT_RADIUS_MS = 25_000;
const MERGE_GAP_MS = 350;
const MAX_SPANS = 20;
const WORD_PAD_MS = 120;
const MAX_SNIPPET_MS = 15_000;

function formatTime(ms: number): string {
  const clamped = Math.max(0, Math.round(ms));
  const hours = Math.floor(clamped / 3_600_000);
  const mins = Math.floor((clamped % 3_600_000) / 60_000);
  const secs = Math.floor((clamped % 60_000) / 1000);
  const tenths = Math.floor((clamped % 1000) / 100);
  if (hours > 0) {
    return `${hours}:${String(mins).padStart(2, '0')}:${String(secs).padStart(2, '0')}.${tenths}`;
  }
  return `${String(mins).padStart(2, '0')}:${String(secs).padStart(2, '0')}.${tenths}`;
}

function isTargetOverlap(word: TimelineWord, targetStartMs: number, targetEndMs: number): boolean {
  return word.end_ms > targetStartMs && word.start_ms < targetEndMs;
}

function mergeSelectedWords(selected: TimelineWord[]): VoiceRefSpan[] {
  const sorted = [...selected].sort((a, b) => a.start_ms - b.start_ms || a.end_ms - b.end_ms);
  const merged: VoiceRefSpan[] = [];
  for (const w of sorted) {
    const start = Math.max(0, Math.round(w.start_ms));
    const end = Math.max(start + 1, Math.round(w.end_ms));
    const prev = merged[merged.length - 1];
    if (prev && start <= prev.end_ms + MERGE_GAP_MS) {
      prev.end_ms = Math.max(prev.end_ms, end);
    } else {
      merged.push({ start_ms: start, end_ms: end });
    }
  }
  if (merged.length <= MAX_SPANS) return merged;
  // Collapse smallest gaps until <= MAX_SPANS.
  while (merged.length > MAX_SPANS) {
    let bestIdx = 0;
    let bestGap = Number.POSITIVE_INFINITY;
    for (let i = 0; i < merged.length - 1; i += 1) {
      const gap = merged[i + 1].start_ms - merged[i].end_ms;
      if (gap < bestGap) {
        bestGap = gap;
        bestIdx = i;
      }
    }
    merged[bestIdx] = {
      start_ms: merged[bestIdx].start_ms,
      end_ms: Math.max(merged[bestIdx].end_ms, merged[bestIdx + 1].end_ms),
    };
    merged.splice(bestIdx + 1, 1);
  }
  return merged;
}

function totalSpanMs(spans: VoiceRefSpan[]): number {
  return spans.reduce((acc, s) => acc + Math.max(0, s.end_ms - s.start_ms), 0);
}

function FamilyVoiceRefModal({
  sessionId,
  durationMs,
  hasSourcePreview,
  words,
  targetStartMs,
  targetEndMs,
  targetText,
  replacementText,
  initialSpans,
  busy = false,
  onClose,
  onSave,
}: FamilyVoiceRefModalProps) {
  const audioRef = useRef<HTMLAudioElement | null>(null);
  const [playingKey, setPlayingKey] = useState<string | null>(null);
  const [playError, setPlayError] = useState<string | null>(null);
  const [anchorIdx, setAnchorIdx] = useState<number | null>(null);

  const nearbyWords = useMemo(() => {
    const lo = Math.max(0, targetStartMs - CONTEXT_RADIUS_MS);
    const hi = Math.min(durationMs, targetEndMs + CONTEXT_RADIUS_MS);
    return words.filter((w) => w.end_ms >= lo && w.start_ms <= hi);
  }, [durationMs, targetEndMs, targetStartMs, words]);

  const selectableNearby = useMemo(
    () => nearbyWords.filter((w) => !isTargetOverlap(w, targetStartMs, targetEndMs)),
    [nearbyWords, targetEndMs, targetStartMs],
  );

  const [selectedIndices, setSelectedIndices] = useState<Set<number>>(() => {
    const next = new Set<number>();
    if (initialSpans.length === 0) return next;
    for (const w of words) {
      if (isTargetOverlap(w, targetStartMs, targetEndMs)) continue;
      if (initialSpans.some((s) => w.end_ms > s.start_ms && w.start_ms < s.end_ms)) {
        next.add(w.index);
      }
    }
    return next;
  });

  const lines = useMemo<DialogueLine[]>(() => {
    const groups: DialogueLine[] = [];
    let current: TimelineWord[] = [];
    const flush = () => {
      if (current.length === 0) return;
      const selectable = current.filter((w) => !isTargetOverlap(w, targetStartMs, targetEndMs));
      groups.push({
        key: `${current[0].index}-${current[current.length - 1].index}`,
        start_ms: current[0].start_ms,
        end_ms: current[current.length - 1].end_ms,
        words: current,
        selectableWords: selectable,
      });
      current = [];
    };
    for (const w of nearbyWords) {
      if (current.length > 0) {
        const prev = current[current.length - 1];
        const gap = w.start_ms - prev.end_ms;
        const endsSentence = /[.!?]["']?$/.test(prev.text.trim());
        if (gap > 650 || (endsSentence && gap > 220) || current.length >= 14) {
          flush();
        }
      }
      current.push(w);
    }
    flush();
    return groups;
  }, [nearbyWords, targetEndMs, targetStartMs]);

  const selectedWords = useMemo(
    () => selectableNearby.filter((w) => selectedIndices.has(w.index)),
    [selectableNearby, selectedIndices],
  );

  const mergedSpans = useMemo(() => mergeSelectedWords(selectedWords), [selectedWords]);
  const selectedMs = totalSpanMs(mergedSpans);
  const selectedSec = selectedMs / 1000;

  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') {
        event.preventDefault();
        onClose();
      }
    };
    window.addEventListener('keydown', onKeyDown);
    return () => {
      window.removeEventListener('keydown', onKeyDown);
      if (audioRef.current) {
        audioRef.current.pause();
        audioRef.current = null;
      }
    };
  }, [onClose]);

  const playSnippet = (key: string, startMs: number, endMs: number) => {
    if (!hasSourcePreview) {
      setPlayError('Attach a source MKV path to preview audio snippets.');
      return;
    }
    const lo = Math.max(0, Math.round(startMs - WORD_PAD_MS));
    const hi = Math.min(durationMs, Math.max(lo + 80, Math.round(endMs + WORD_PAD_MS)));
    const clampedHi = Math.min(hi, lo + MAX_SNIPPET_MS);
    setPlayError(null);
    if (audioRef.current) {
      audioRef.current.pause();
      audioRef.current = null;
    }
    const url = `/family/sessions/${encodeURIComponent(sessionId)}/audio-snippet?start_ms=${lo}&end_ms=${clampedHi}`;
    const audio = new Audio(url);
    audioRef.current = audio;
    setPlayingKey(key);
    audio.onended = () => {
      if (audioRef.current === audio) setPlayingKey(null);
    };
    audio.onerror = () => {
      if (audioRef.current === audio) {
        setPlayingKey(null);
        setPlayError('Could not load audio snippet for that moment.');
      }
    };
    void audio.play().catch(() => {
      if (audioRef.current === audio) {
        setPlayingKey(null);
        setPlayError('Audio playback was blocked or failed.');
      }
    });
  };

  const toggleWord = (word: TimelineWord, shiftKey: boolean) => {
    setSelectedIndices((prev) => {
      const next = new Set(prev);
      if (shiftKey && anchorIdx !== null) {
        const lo = Math.min(anchorIdx, word.index);
        const hi = Math.max(anchorIdx, word.index);
        for (const candidate of selectableNearby) {
          if (candidate.index >= lo && candidate.index <= hi) {
            next.add(candidate.index);
          }
        }
      } else if (next.has(word.index)) {
        next.delete(word.index);
      } else {
        next.add(word.index);
      }
      return next;
    });
    setAnchorIdx(word.index);
  };

  const toggleLine = (line: DialogueLine) => {
    if (line.selectableWords.length === 0) return;
    const allSelected = line.selectableWords.every((w) => selectedIndices.has(w.index));
    setSelectedIndices((prev) => {
      const next = new Set(prev);
      for (const w of line.selectableWords) {
        if (allSelected) {
          next.delete(w.index);
        } else {
          next.add(w.index);
        }
      }
      return next;
    });
  };

  const meterTone =
    selectedWords.length === 0
      ? 'bg-slate-700/60 border-slate-500/40 text-slate-200'
      : selectedSec >= 1.0
        ? 'bg-emerald-500/20 border-emerald-400/50 text-emerald-100'
        : selectedSec >= 0.6
          ? 'bg-sky-500/20 border-sky-400/50 text-sky-100'
          : 'bg-amber-500/20 border-amber-400/50 text-amber-100';

  const meterLabel =
    selectedWords.length === 0
      ? 'Auto mode (uses ±6s nearby speech)'
      : selectedSec >= 1.0
        ? `${selectedSec.toFixed(1)}s selected · Great voice sample`
        : selectedSec >= 0.6
          ? `${selectedSec.toFixed(1)}s selected · Usable sample`
          : `${selectedSec.toFixed(1)}s selected · Pick a bit more (≥0.6s)`;

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-black/75 p-4"
      onClick={onClose}
    >
      <div
        className="w-full max-w-3xl max-h-[85vh] rounded-xl border border-violet-400/45 bg-slate-950 shadow-2xl flex flex-col overflow-hidden"
        onClick={(e) => e.stopPropagation()}
      >
        <div className="px-4 py-3 border-b border-[var(--border-color)] flex flex-wrap items-center justify-between gap-2 bg-slate-900/90">
          <div>
            <h3 className="text-sm font-semibold text-white">
              Pick Actor Voice for &ldquo;{replacementText || 'replacement'}&rdquo;
            </h3>
            <p className="text-[11px] text-[var(--text-muted)]">
              Replacing{' '}
              <span className="font-mono text-rose-200">&ldquo;{targetText || 'selected word'}&rdquo;</span>{' '}
              at {formatTime(targetStartMs)}–{formatTime(targetEndMs)}. Click words spoken by the{' '}
              <span className="text-violet-200 font-medium">same actor</span> (skip other actors in between).
              Click <span className="text-cyan-200">▶</span> or right-click any word to hear it.
            </p>
          </div>
          <button
            type="button"
            className="text-xs px-2 py-1 rounded bg-slate-800 hover:bg-slate-700 text-slate-200"
            onClick={onClose}
          >
            Close
          </button>
        </div>

        <div className="px-4 py-2 border-b border-[var(--border-color)] flex flex-wrap items-center gap-2 bg-slate-900/50 text-xs">
          <span className={`px-2.5 py-0.5 rounded-full border font-medium ${meterTone}`}>
            {meterLabel}
          </span>
          {mergedSpans.length > 0 && (
            <span className="text-[var(--text-muted)] font-mono text-[11px]">
              {selectedWords.length} word{selectedWords.length === 1 ? '' : 's'} · {mergedSpans.length} span
              {mergedSpans.length === 1 ? '' : 's'}
            </span>
          )}
          <span className="text-[11px] text-[var(--text-muted)] ml-auto">
            Tip: Shift+Click selects a range
          </span>
        </div>

        {playError && (
          <div className="px-4 py-1.5 bg-amber-500/15 border-b border-amber-400/30 text-amber-100 text-xs">
            {playError}
          </div>
        )}

        <div className="flex-1 overflow-y-auto px-4 py-3 flex flex-col gap-2.5">
          {lines.length === 0 ? (
            <div className="text-xs text-[var(--text-muted)] py-6 text-center">
              No transcript words found within ±25 seconds of this word.
            </div>
          ) : (
            lines.map((line) => {
              const allPicked =
                line.selectableWords.length > 0 &&
                line.selectableWords.every((w) => selectedIndices.has(w.index));
              const somePicked =
                !allPicked && line.selectableWords.some((w) => selectedIndices.has(w.index));
              const linePlaying = playingKey === `line:${line.key}`;
              const containsTarget = line.words.some((w) =>
                isTargetOverlap(w, targetStartMs, targetEndMs),
              );
              return (
                <div
                  key={line.key}
                  className={`rounded-lg border p-2.5 flex flex-col gap-2 ${
                    containsTarget
                      ? 'border-violet-400/50 bg-violet-500/10'
                      : somePicked || allPicked
                        ? 'border-emerald-400/40 bg-emerald-500/5'
                        : 'border-slate-700/80 bg-slate-900/60'
                  }`}
                >
                  <div className="flex flex-wrap items-center gap-2 text-[11px]">
                    <span className="font-mono text-slate-400">
                      {formatTime(line.start_ms)} – {formatTime(line.end_ms)}
                    </span>
                    <button
                      type="button"
                      disabled={!hasSourcePreview}
                      className={`px-2 py-0.5 rounded border transition disabled:opacity-40 ${
                        linePlaying
                          ? 'bg-cyan-500/30 border-cyan-300 text-cyan-100'
                          : 'bg-slate-800 border-slate-600 text-cyan-200 hover:bg-slate-700'
                      }`}
                      onClick={() => playSnippet(`line:${line.key}`, line.start_ms, line.end_ms)}
                    >
                      {linePlaying ? '▶ Playing…' : '▶ Hear Line'}
                    </button>
                    {line.selectableWords.length > 0 && (
                      <button
                        type="button"
                        className={`px-2 py-0.5 rounded border transition ${
                          allPicked
                            ? 'bg-emerald-500/25 border-emerald-400/60 text-emerald-100 hover:bg-emerald-500/35'
                            : 'bg-slate-800 border-slate-600 text-slate-200 hover:bg-slate-700'
                        }`}
                        onClick={() => toggleLine(line)}
                      >
                        {allPicked ? '✓ Using Line' : '+ Select Line'}
                      </button>
                    )}
                    {containsTarget && (
                      <span className="ml-auto text-[10px] font-medium text-violet-200">
                        Same line as flagged word
                      </span>
                    )}
                  </div>
                  <div className="flex flex-wrap items-center gap-1.5">
                    {line.words.map((word) => {
                      const isTarget = isTargetOverlap(word, targetStartMs, targetEndMs);
                      if (isTarget) {
                        return (
                          <span
                            key={word.index}
                            title="Word being replaced (excluded from voice reference)"
                            className="inline-flex items-center gap-1 px-2 py-1 rounded border border-rose-400/50 bg-rose-500/20 text-rose-100 text-xs font-semibold"
                          >
                            {word.text}
                            <span className="text-violet-200 font-normal">→ {replacementText}</span>
                          </span>
                        );
                      }
                      const picked = selectedIndices.has(word.index);
                      const wordPlaying = playingKey === `word:${word.index}`;
                      return (
                        <span
                          key={word.index}
                          className={`inline-flex items-center rounded border text-xs overflow-hidden transition ${
                            picked
                              ? 'border-violet-300 bg-violet-500/35 text-white shadow-sm'
                              : word.aligned
                                ? 'border-slate-600 bg-slate-800/80 text-slate-100'
                                : 'border-dashed border-slate-500 bg-slate-800/50 text-slate-200'
                          }`}
                        >
                          <button
                            type="button"
                            className="px-2 py-1 hover:bg-white/10"
                            title={`Click to ${picked ? 'remove' : 'select'} · Shift+Click for range · Right-click to hear`}
                            onClick={(e) => toggleWord(word, e.shiftKey)}
                            onContextMenu={(e) => {
                              e.preventDefault();
                              playSnippet(`word:${word.index}`, word.start_ms, word.end_ms);
                            }}
                          >
                            {word.text}
                          </button>
                          <button
                            type="button"
                            disabled={!hasSourcePreview}
                            title="Hear just this word"
                            className={`px-1.5 py-1 border-l border-white/10 text-[10px] hover:bg-cyan-500/25 disabled:opacity-30 ${
                              wordPlaying ? 'bg-cyan-500/35 text-cyan-100' : 'text-cyan-200/80'
                            }`}
                            onClick={() =>
                              playSnippet(`word:${word.index}`, word.start_ms, word.end_ms)
                            }
                          >
                            ▶
                          </button>
                        </span>
                      );
                    })}
                  </div>
                </div>
              );
            })
          )}
        </div>

        <div className="px-4 py-3 border-t border-[var(--border-color)] bg-slate-900/90 flex flex-wrap items-center gap-2 text-xs">
          <button
            type="button"
            disabled={busy || (selectedWords.length === 0 && initialSpans.length === 0)}
            className="px-2.5 py-1.5 rounded bg-slate-800 hover:bg-slate-700 text-slate-200 border border-slate-600 disabled:opacity-40"
            onClick={() => {
              setSelectedIndices(new Set());
              if (initialSpans.length > 0) {
                onSave([]);
              }
            }}
          >
            Reset to Auto (±6s)
          </button>
          <div className="ml-auto flex items-center gap-2">
            <button
              type="button"
              className="px-3 py-1.5 rounded bg-slate-800 hover:bg-slate-700 text-slate-200"
              onClick={onClose}
            >
              Cancel
            </button>
            <button
              type="button"
              disabled={busy || (selectedWords.length > 0 && selectedSec < 0.6)}
              className="px-3 py-1.5 rounded bg-violet-600 hover:bg-violet-500 text-white font-semibold disabled:opacity-40"
              onClick={() => onSave(mergedSpans)}
            >
              {busy ? 'Saving…' : 'Save Actor Voice & Preview'}
            </button>
          </div>
        </div>
      </div>
    </div>
  );
}

export default FamilyVoiceRefModal;
