import { useMemo, useState } from 'react';
import type { TimelineEdit, TimelineWord } from './FamilyTimeline';

export type LanguageGroupId = 'f_words' | 's_words' | 'crass' | 'mild' | 'religious' | 'custom';

interface LanguageGroupDef {
  id: Exclude<LanguageGroupId, 'custom'>;
  label: string;
  terms: string[];
}

const LANGUAGE_GROUPS: LanguageGroupDef[] = [
  {
    id: 'f_words',
    label: 'F-words',
    terms: [
      'fuck', 'fucks', 'fucked', 'fucking', 'fuckin', 'fucker', 'fuckers',
      'motherfucker', 'motherfucking', 'motherfuckers', 'wtf',
    ],
  },
  {
    id: 's_words',
    label: 'S-words',
    terms: [
      'shit', 'shits', 'shitty', 'shitting', 'bullshit', 'horseshit',
      'dipshit', 'batshit', 'apeshit', 'shithead',
    ],
  },
  {
    id: 'crass',
    label: 'Crass',
    terms: [
      'ass', 'asses', 'asshole', 'assholes', 'badass', 'dumbass', 'jackass', 'smartass',
      'bitch', 'bitches', 'bitching', 'bitchy', 'son of a bitch',
      'bastard', 'bastards', 'dick', 'dicks', 'dickhead', 'cock', 'cocks',
      'pussy', 'piss', 'pissed', 'pissing', 'prick', 'twat', 'cunt',
      'whore', 'slut', 'douche', 'douchebag',
    ],
  },
  {
    id: 'mild',
    label: 'Mild',
    terms: ['damn', 'damned', 'dammit', 'damnit', 'hell', 'crap', 'crappy', 'suck', 'sucks', 'screw', 'screwed'],
  },
  {
    id: 'religious',
    label: 'Religious',
    terms: [
      'goddamn', 'goddamned', 'goddammit', 'god damn', 'jesus', 'jesus christ',
      'christ', 'oh my god', "for god's sake",
    ],
  },
];

function cleanToken(text: string): string {
  return text
    .toLowerCase()
    .replace(/\u2019/g, "'")
    .replace(/^[^a-z0-9']+|[^a-z0-9']+$/g, '');
}

function formatMs(ms: number): string {
  const clamped = Math.max(0, Math.round(ms));
  const hours = Math.floor(clamped / 3_600_000);
  const mins = Math.floor((clamped % 3_600_000) / 60_000);
  const secs = Math.floor((clamped % 60_000) / 1000);
  const rem = clamped % 1000;
  return `${String(hours).padStart(2, '0')}:${String(mins).padStart(2, '0')}:${String(secs).padStart(2, '0')}.${String(rem).padStart(3, '0')}`;
}

export type AuditHitStatus = 'left_in' | 'mute' | 'replace' | 'skip';

export interface LanguageAuditHit {
  key: string;
  group: LanguageGroupId;
  start_ms: number;
  end_ms: number;
  matched_text: string;
  first_word: TimelineWord;
  aligned: boolean;
  context_before: string;
  context_after: string;
  status: AuditHitStatus;
  replacement_text?: string | null;
}

function hitStatus(startMs: number, endMs: number, edits: TimelineEdit[]): { status: AuditHitStatus; replacement_text?: string | null } {
  let result: { status: AuditHitStatus; replacement_text?: string | null } = { status: 'left_in' };
  for (const edit of edits) {
    if (edit.end_ms > startMs && edit.start_ms < endMs) {
      if (edit.action === 'skip') return { status: 'skip' };
      if (edit.replacement_text) {
        result = { status: 'replace', replacement_text: edit.replacement_text };
      } else if (result.status !== 'replace') {
        result = { status: 'mute' };
      }
    }
  }
  return result;
}

interface ParsedRule {
  tokens: string[];
  prefixLast?: boolean;
}

function parseTerm(raw: string): ParsedRule | null {
  const cleaned = raw.trim().toLowerCase().replace(/\u2019/g, "'");
  if (!cleaned) return null;
  const parts = cleaned.split(/\s+/).filter(Boolean);
  if (parts.length === 0 || parts.length > 6) return null;
  const last = parts[parts.length - 1];
  const prefixLast = last.endsWith('*') && last.length > 1;
  const normalized = parts.map((p, idx) =>
    cleanToken(idx === parts.length - 1 && prefixLast ? p.slice(0, -1) : p),
  );
  if (normalized.some((t) => !t)) return null;
  return { tokens: normalized, prefixLast };
}

function scanLanguageHits(
  words: TimelineWord[],
  edits: TimelineEdit[],
  customInput: string,
): LanguageAuditHit[] {
  if (words.length === 0) return [];
  const tokens = words.map((w) => cleanToken(w.text));
  const rulesByGroup: Array<{ id: LanguageGroupId; rules: ParsedRule[] }> = LANGUAGE_GROUPS.map((g) => ({
    id: g.id,
    rules: g.terms.map(parseTerm).filter((r): r is ParsedRule => r !== null),
  }));
  const customRules = customInput
    .split(',')
    .map(parseTerm)
    .filter((r): r is ParsedRule => r !== null);
  if (customRules.length > 0) {
    rulesByGroup.push({ id: 'custom', rules: customRules });
  }

  const hits: LanguageAuditHit[] = [];
  const seenSpans = new Set<string>();
  for (let i = 0; i < words.length; i += 1) {
    if (!tokens[i]) continue;
    for (const group of rulesByGroup) {
      for (const rule of group.rules) {
        const len = rule.tokens.length;
        if (i + len > words.length) continue;
        let matched = true;
        for (let k = 0; k < len; k += 1) {
          const isLastPrefix = k === len - 1 && rule.prefixLast;
          if (isLastPrefix ? !tokens[i + k].startsWith(rule.tokens[k]) : tokens[i + k] !== rule.tokens[k]) {
            matched = false;
            break;
          }
        }
        if (!matched) continue;
        const first = words[i];
        const last = words[i + len - 1];
        const dedupKey = `${group.id}:${first.start_ms}:${last.end_ms}`;
        if (seenSpans.has(dedupKey)) continue;
        seenSpans.add(dedupKey);
        const st = hitStatus(first.start_ms, Math.max(first.start_ms + 20, last.end_ms), edits);
        hits.push({
          key: dedupKey,
          group: group.id,
          start_ms: first.start_ms,
          end_ms: Math.max(first.start_ms + 20, last.end_ms),
          matched_text: words.slice(i, i + len).map((w) => w.text).join(' '),
          first_word: first,
          aligned: words.slice(i, i + len).every((w) => w.aligned),
          context_before: words.slice(Math.max(0, i - 4), i).map((w) => w.text).join(' '),
          context_after: words.slice(i + len, Math.min(words.length, i + len + 4)).map((w) => w.text).join(' '),
          status: st.status,
          replacement_text: st.replacement_text,
        });
      }
    }
  }
  return hits.sort((a, b) => a.start_ms - b.start_ms);
}

// eslint-disable-next-line react-refresh/only-export-components
export function countLeftInLanguageHits(words: TimelineWord[], edits: TimelineEdit[]): number {
  if (words.length === 0) return 0;
  return scanLanguageHits(words, edits, '').filter((h) => h.status === 'left_in').length;
}

interface TranscribeState {
  status: string;
  progress_pct?: number | null;
  stage?: string | null;
  error?: string | null;
  word_count?: number | null;
}

interface FamilyLanguageAuditProps {
  words: TimelineWord[];
  effectiveEdits: TimelineEdit[];
  busy: boolean;
  hasSourcePreview: boolean;
  transcribeState: TranscribeState | null;
  onStartTranscribe: () => void;
  onJumpToWord: (startMs: number, endMs: number) => void;
  onMuteSpan: (startMs: number, endMs: number, label: string) => void;
  onReplaceSpan: (startMs: number, endMs: number) => void;
  onBatchMute: (items: Array<{ start_ms: number; end_ms: number }>, groupLabel: string) => void;
}

function FamilyLanguageAudit({
  words,
  effectiveEdits,
  busy,
  hasSourcePreview,
  transcribeState,
  onStartTranscribe,
  onJumpToWord,
  onMuteSpan,
  onReplaceSpan,
  onBatchMute,
}: FamilyLanguageAuditProps) {
  const [selectedGroup, setSelectedGroup] = useState<'all' | 'replaced' | LanguageGroupId>('all');
  const [customTerms, setCustomTerms] = useState('');
  const [leftInOnly, setLeftInOnly] = useState(true);

  const allHits = useMemo(
    () => scanLanguageHits(words, effectiveEdits, customTerms),
    [words, effectiveEdits, customTerms],
  );

  const replacedHits = useMemo<LanguageAuditHit[]>(() => {
    const out: LanguageAuditHit[] = [];
    for (const edit of effectiveEdits) {
      if (edit.action !== 'mute' || !edit.replacement_text) continue;
      let firstIdx = -1;
      let lastIdx = -1;
      for (let i = 0; i < words.length; i += 1) {
        if (words[i].end_ms > edit.start_ms && words[i].start_ms < edit.end_ms) {
          if (firstIdx < 0) firstIdx = i;
          lastIdx = i;
        }
      }
      const matched =
        firstIdx >= 0
          ? words.slice(firstIdx, lastIdx + 1)
          : [];
      out.push({
        key: `replaced:${edit.start_ms}:${edit.end_ms}`,
        group: 'custom',
        start_ms: edit.start_ms,
        end_ms: edit.end_ms,
        matched_text: matched.map((w) => w.text).join(' ') || '(selected span)',
        first_word: matched[0] ?? words[0],
        aligned: matched.length > 0 && matched.every((w) => w.aligned),
        context_before:
          firstIdx > 0 ? words.slice(Math.max(0, firstIdx - 4), firstIdx).map((w) => w.text).join(' ') : '',
        context_after:
          lastIdx >= 0 ? words.slice(lastIdx + 1, Math.min(words.length, lastIdx + 5)).map((w) => w.text).join(' ') : '',
        status: 'replace',
        replacement_text: edit.replacement_text,
      });
    }
    return out.sort((a, b) => a.start_ms - b.start_ms);
  }, [effectiveEdits, words]);

  const countsByGroup = useMemo(() => {
    const map: Record<string, { leftIn: number; total: number }> = {
      all: { leftIn: 0, total: 0 },
    };
    for (const g of LANGUAGE_GROUPS) map[g.id] = { leftIn: 0, total: 0 };
    map.custom = { leftIn: 0, total: 0 };
    for (const hit of allHits) {
      map.all.total += 1;
      map[hit.group].total += 1;
      if (hit.status === 'left_in') {
        map.all.leftIn += 1;
        map[hit.group].leftIn += 1;
      }
    }
    return map;
  }, [allHits]);

  const visibleHits = useMemo(() => {
    if (selectedGroup === 'replaced') return replacedHits;
    return allHits.filter((hit) => {
      if (selectedGroup !== 'all' && hit.group !== selectedGroup) return false;
      if (leftInOnly && hit.status !== 'left_in') return false;
      return true;
    });
  }, [allHits, replacedHits, selectedGroup, leftInOnly]);

  const hiddenByLeftInCount = useMemo(() => {
    if (selectedGroup !== 'custom' || !leftInOnly) return 0;
    return allHits.filter((h) => h.group === 'custom' && h.status !== 'left_in').length;
  }, [allHits, selectedGroup, leftInOnly]);

  const visibleLeftIn = useMemo(
    () => (selectedGroup === 'replaced' ? [] : visibleHits.filter((h) => h.status === 'left_in')),
    [selectedGroup, visibleHits],
  );

  const groupLabel =
    selectedGroup === 'all'
      ? 'Language Audit'
      : selectedGroup === 'replaced'
        ? 'Replaced words'
        : selectedGroup === 'custom'
          ? 'Custom search'
          : LANGUAGE_GROUPS.find((g) => g.id === selectedGroup)?.label ?? selectedGroup;

  if (words.length === 0) {
    const isRunning = transcribeState?.status === 'running';
    const pct = Math.min(100, Math.max(0, transcribeState?.progress_pct ?? 0));
    return (
      <div className="flex-1 overflow-y-auto p-4 flex flex-col items-start justify-center gap-3 text-xs text-[var(--text-muted)]">
        <div className="text-sm font-semibold text-white">No local transcript attached yet</div>
        <p className="max-w-md leading-relaxed">
          Community Server Plans stay strictly transcript-free. Run a fast audio-only transcription pass (no video scan needed) to audit every curse word left in this movie before rendering.
        </p>
        {isRunning ? (
          <div className="w-full max-w-md space-y-1.5 rounded-lg border border-sky-400/40 bg-sky-500/10 p-3 text-sky-100">
            <div className="flex items-center justify-between gap-2">
              <span>{transcribeState?.stage || 'Transcribing audio track…'}</span>
              <span className="font-mono font-bold tabular-nums">{pct.toFixed(0)}%</span>
            </div>
            <div className="w-full h-1.5 rounded-full bg-slate-800 overflow-hidden">
              <div
                className="h-full bg-gradient-to-r from-sky-400 to-cyan-300 transition-all duration-300"
                style={{ width: `${pct}%` }}
              />
            </div>
          </div>
        ) : (
          <button
            type="button"
            disabled={!hasSourcePreview || busy}
            onClick={onStartTranscribe}
            className="btn btn-primary text-xs"
          >
            Generate Fast Audio Transcript
          </button>
        )}
        {transcribeState?.status === 'failed' && transcribeState.error && (
          <div className="text-red-300">Transcription failed: {transcribeState.error}</div>
        )}
      </div>
    );
  }

  return (
    <div className="flex-1 min-h-0 flex flex-col overflow-hidden text-xs">
      <div className="p-2.5 border-b border-[var(--border-color)] flex flex-col gap-2">
        <div className="flex flex-wrap gap-1">
          <button
            type="button"
            onClick={() => setSelectedGroup('all')}
            className={`px-2 py-0.5 rounded border transition ${
              selectedGroup === 'all'
                ? 'border-cyan-400/70 bg-cyan-500/25 text-white font-semibold'
                : 'border-[var(--border-color)] bg-[var(--bg-tertiary)] text-[var(--text-muted)] hover:text-white'
            }`}
          >
            All ({countsByGroup.all.leftIn}/{countsByGroup.all.total})
          </button>
          {LANGUAGE_GROUPS.map((g) => (
            <button
              key={g.id}
              type="button"
              onClick={() => setSelectedGroup(g.id)}
              className={`px-2 py-0.5 rounded border transition ${
                selectedGroup === g.id
                  ? 'border-amber-400/70 bg-amber-500/25 text-white font-semibold'
                  : 'border-[var(--border-color)] bg-[var(--bg-tertiary)] text-[var(--text-muted)] hover:text-white'
              }`}
            >
              {g.label} ({countsByGroup[g.id].leftIn}/{countsByGroup[g.id].total})
            </button>
          ))}
          {(customTerms.trim() || countsByGroup.custom.total > 0) && (
            <button
              type="button"
              onClick={() => setSelectedGroup('custom')}
              className={`px-2 py-0.5 rounded border transition ${
                selectedGroup === 'custom'
                  ? 'border-cyan-400/70 bg-cyan-500/25 text-white font-semibold'
                  : 'border-[var(--border-color)] bg-[var(--bg-tertiary)] text-[var(--text-muted)] hover:text-white'
              }`}
            >
              Search ({countsByGroup.custom.leftIn}/{countsByGroup.custom.total})
            </button>
          )}
          {replacedHits.length > 0 && (
            <button
              type="button"
              onClick={() => setSelectedGroup('replaced')}
              className={`px-2 py-0.5 rounded border transition ${
                selectedGroup === 'replaced'
                  ? 'border-violet-300 bg-violet-500/40 text-white font-semibold'
                  : 'border-violet-400/70 bg-violet-500/25 text-violet-100 hover:bg-violet-500/35'
              }`}
            >
              Replaced ({replacedHits.length})
            </button>
          )}
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <div className="relative flex-1 min-w-[200px] flex items-center">
            <input
              type="text"
              value={customTerms}
              onChange={(e) => {
                const next = e.target.value;
                setCustomTerms(next);
                if (next.trim()) {
                  setSelectedGroup('custom');
                } else if (selectedGroup === 'custom') {
                  setSelectedGroup('all');
                }
              }}
              placeholder="Search word or phrase (e.g. damn, ass, son of a, fuck*)…"
              className="w-full rounded bg-slate-950/90 border border-slate-500/70 focus:border-cyan-400 focus:outline-none px-2.5 py-1.5 pr-7 text-xs text-white placeholder:text-slate-400"
            />
            {customTerms && (
              <button
                type="button"
                aria-label="Clear word search"
                onClick={() => {
                  setCustomTerms('');
                  if (selectedGroup === 'custom') setSelectedGroup('all');
                }}
                className="absolute right-1.5 text-slate-400 hover:text-white px-1 text-sm leading-none"
              >
                ×
              </button>
            )}
          </div>
          {selectedGroup !== 'replaced' && (
            <label className="flex items-center gap-1.5 cursor-pointer text-slate-200 whitespace-nowrap">
              <input
                type="checkbox"
                checked={leftInOnly}
                onChange={(e) => setLeftInOnly(e.target.checked)}
              />
              <span>Left in only</span>
            </label>
          )}
          {visibleLeftIn.length > 0 && (
            <button
              type="button"
              disabled={busy}
              onClick={() =>
                onBatchMute(
                  visibleLeftIn.map((h) => ({ start_ms: h.start_ms, end_ms: h.end_ms })),
                  groupLabel,
                )
              }
              className="px-2.5 py-1 rounded bg-amber-500/90 hover:bg-amber-400 text-slate-950 font-semibold disabled:opacity-40 whitespace-nowrap"
            >
              Mute All Left In ({visibleLeftIn.length})
            </button>
          )}
        </div>
      </div>

      <div className="flex-1 overflow-y-auto p-2.5 space-y-1.5">
        {visibleHits.length === 0 ? (
          <div className="py-6 text-center text-[var(--text-muted)] space-y-2">
            <div>
              {selectedGroup === 'replaced'
                ? 'No replaced words in this movie yet.'
                : leftInOnly
                  ? 'No unfiltered matches left in this group.'
                  : 'No matches found in the local transcript for this group.'}
            </div>
            {hiddenByLeftInCount > 0 && (
              <button
                type="button"
                onClick={() => setLeftInOnly(false)}
                className="px-2.5 py-1 rounded border border-cyan-400/50 bg-cyan-500/15 text-cyan-100 hover:bg-cyan-500/25 font-medium"
              >
                {hiddenByLeftInCount} already muted/replaced/skipped — Show all matches
              </button>
            )}
          </div>
        ) : (
          visibleHits.map((hit) => (
            <div
              key={hit.key}
              className="p-2 rounded-lg border border-[var(--border-color)] bg-[var(--bg-tertiary)]/30 flex flex-col gap-1"
            >
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div className="flex flex-wrap items-center gap-1.5">
                  <button
                    type="button"
                    onClick={() => onJumpToWord(hit.start_ms, hit.end_ms)}
                    className="font-mono text-cyan-200 hover:underline"
                  >
                    {formatMs(hit.start_ms)}
                  </button>
                  {hit.status === 'left_in' && (
                    <span className="px-1.5 py-0.5 rounded bg-rose-500/20 border border-rose-400/40 text-rose-200 font-semibold text-[10px] uppercase">
                      Left In
                    </span>
                  )}
                  {hit.status === 'mute' && (
                    <span className="px-1.5 py-0.5 rounded bg-amber-500/20 border border-amber-400/40 text-amber-200 font-semibold text-[10px] uppercase">
                      Muted
                    </span>
                  )}
                  {hit.status === 'replace' && (
                    <span className="px-1.5 py-0.5 rounded bg-violet-500/25 border border-violet-400/45 text-violet-100 font-semibold text-[10px]">
                      → &ldquo;{hit.replacement_text}&rdquo;
                    </span>
                  )}
                  {hit.status === 'skip' && (
                    <span className="px-1.5 py-0.5 rounded bg-slate-600/35 border border-slate-500/40 text-slate-300 font-semibold text-[10px] uppercase">
                      Skipped
                    </span>
                  )}
                  {!hit.aligned && (
                    <span
                      title="Approximate Whisper timing — click Replace/Jump and use Tighten ±1m (Nyra) for exact word edges"
                      className="px-1.5 py-0.5 rounded border border-dashed border-amber-400/50 text-amber-200 text-[10px]"
                    >
                      approx
                    </span>
                  )}
                </div>
                <div className="flex items-center gap-1">
                  <button
                    type="button"
                    onClick={() => onJumpToWord(hit.start_ms, hit.end_ms)}
                    className="px-2 py-0.5 rounded bg-[var(--bg-tertiary)] hover:bg-slate-600 text-white"
                  >
                    Jump
                  </button>
                  {hit.status === 'left_in' && (
                    <>
                      <button
                        type="button"
                        disabled={busy}
                        onClick={() => onMuteSpan(hit.start_ms, hit.end_ms, hit.matched_text)}
                        className="px-2 py-0.5 rounded bg-amber-500/90 hover:bg-amber-400 text-slate-950 font-semibold disabled:opacity-40"
                      >
                        Mute
                      </button>
                      <button
                        type="button"
                        disabled={busy}
                        onClick={() => onReplaceSpan(hit.start_ms, hit.end_ms)}
                        className="px-2 py-0.5 rounded bg-violet-600/90 hover:bg-violet-500 text-white font-semibold disabled:opacity-40"
                      >
                        Replace
                      </button>
                    </>
                  )}
                </div>
              </div>
              <div className="text-[12px] text-slate-200 leading-snug">
                {hit.context_before && <span className="text-slate-400">{hit.context_before} </span>}
                <span className="px-1 rounded bg-rose-500/25 text-rose-100 font-semibold">
                  {hit.matched_text}
                </span>
                {hit.context_after && <span className="text-slate-400"> {hit.context_after}</span>}
              </div>
            </div>
          ))
        )}
      </div>
    </div>
  );
}

export default FamilyLanguageAudit;
