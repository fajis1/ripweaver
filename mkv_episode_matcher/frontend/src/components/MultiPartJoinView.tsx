import React, { useCallback, useEffect, useRef, useState } from 'react';

interface CandidateFile {
  path: string;
  name: string;
  folder: string;
  size_bytes: number;
}

interface SuggestedPair {
  label: string;
  part1_path: string;
  part2_path: string;
}

interface StreamPartInfo {
  path: string;
  name: string;
  duration_ms: number;
  size_bytes: number;
  video: { codec_name: string; width: number; height: number; r_frame_rate: string };
  audio: Array<{ index: number; codec_name: string; channels: number; sample_rate: number; language: string }>;
  subtitle_count: number;
}

interface InspectResult {
  part1: StreamPartInfo;
  part2: StreamPartInfo;
  compatibility: {
    lossless_compatible: boolean;
    warnings: string[];
    combined_duration_ms: number;
  };
  mkvmerge_available: boolean;
  suggested_destination: string;
}

interface JoinJobStatus {
  job_id: string;
  status: 'running' | 'completed' | 'failed';
  stage: string;
  progress_pct: number;
  destination_path: string;
  duration_ms: number | null;
  size_bytes: number | null;
  mode: string;
  error: string | null;
}

const WINDOW_MS = 60_000;

function fmtTime(ms: number): string {
  const safe = Math.max(0, Math.round(ms));
  const hours = Math.floor(safe / 3_600_000);
  const mins = Math.floor((safe % 3_600_000) / 60_000);
  const secs = Math.floor((safe % 60_000) / 1000);
  const tenths = Math.floor((safe % 1000) / 100);
  if (hours > 0) {
    return `${hours}:${String(mins).padStart(2, '0')}:${String(secs).padStart(2, '0')}.${tenths}`;
  }
  return `${String(mins).padStart(2, '0')}:${String(secs).padStart(2, '0')}.${tenths}`;
}

function fmtSize(bytes: number): string {
  if (bytes >= 1024 ** 3) return `${(bytes / 1024 ** 3).toFixed(1)} GB`;
  return `${(bytes / 1024 ** 2).toFixed(0)} MB`;
}

interface WaveformBarProps {
  peaks: number[];
  windowStartMs: number;
  windowEndMs: number;
  cutMs: number;
  cutSide: 'tail' | 'head';
  onSeek: (absMs: number) => void;
}

const WaveformBar: React.FC<WaveformBarProps> = ({
  peaks,
  windowStartMs,
  windowEndMs,
  cutMs,
  cutSide,
  onSeek,
}) => {
  const span = Math.max(1, windowEndMs - windowStartMs);
  const cutPct = Math.min(100, Math.max(0, ((cutMs - windowStartMs) / span) * 100));
  const handleClick = (event: React.MouseEvent<HTMLDivElement>) => {
    const rect = event.currentTarget.getBoundingClientRect();
    const frac = Math.min(1, Math.max(0, (event.clientX - rect.left) / Math.max(1, rect.width)));
    onSeek(Math.round(windowStartMs + frac * span));
  };
  return (
    <div
      role="slider"
      aria-label={cutSide === 'tail' ? 'Part 1 end trim timeline' : 'Part 2 start trim timeline'}
      aria-valuemin={windowStartMs}
      aria-valuemax={windowEndMs}
      aria-valuenow={cutMs}
      tabIndex={0}
      onClick={handleClick}
      className="relative h-14 w-full cursor-pointer overflow-hidden rounded-lg border border-[var(--border-color)] bg-slate-950/90 select-none"
    >
      <div className="flex h-full items-center gap-[1px] px-0.5">
        {(peaks.length ? peaks : Array.from({ length: 80 }, () => 0.15)).map((peak, idx) => (
          <div
            key={idx}
            className="flex-1 rounded-full bg-cyan-400/75"
            style={{ height: `${Math.max(8, Math.round(peak * 95))}%` }}
          />
        ))}
      </div>
      {cutSide === 'tail' && (
        <div
          className="pointer-events-none absolute inset-y-0 right-0 bg-red-500/35 border-l-2 border-amber-300"
          style={{ width: `${Math.max(0, 100 - cutPct)}%` }}
        />
      )}
      {cutSide === 'head' && (
        <div
          className="pointer-events-none absolute inset-y-0 left-0 bg-red-500/35 border-r-2 border-amber-300"
          style={{ width: `${Math.max(0, cutPct)}%` }}
        />
      )}
    </div>
  );
};

const MultiPartJoinView: React.FC = () => {
  const [candidates, setCandidates] = useState<CandidateFile[]>([]);
  const [pairs, setPairs] = useState<SuggestedPair[]>([]);
  const [mkvmergeAvailable, setMkvmergeAvailable] = useState(false);
  const [part1Path, setPart1Path] = useState('');
  const [part2Path, setPart2Path] = useState('');
  const [inspected, setInspected] = useState<InspectResult | null>(null);
  const [inspecting, setInspecting] = useState(false);
  const [part1EndMs, setPart1EndMs] = useState<number>(0);
  const [part2StartMs, setPart2StartMs] = useState<number>(0);
  const [wave1, setWave1] = useState<number[]>([]);
  const [wave2, setWave2] = useState<number[]>([]);
  const [seamKey, setSeamKey] = useState<string | null>(null);
  const [destinationPath, setDestinationPath] = useState('');
  const [joinMode, setJoinMode] = useState<'mkvmerge_lossless' | 'ffmpeg_reencode'>('mkvmerge_lossless');
  const [joinJob, setJoinJob] = useState<JoinJobStatus | null>(null);
  const [error, setError] = useState('');
  const video1Ref = useRef<HTMLVideoElement | null>(null);
  const video2Ref = useRef<HTMLVideoElement | null>(null);

  const loadCandidates = useCallback(async () => {
    try {
      const res = await fetch('/join/candidates');
      if (!res.ok) return;
      const data = await res.json();
      setCandidates(Array.isArray(data.files) ? data.files : []);
      setPairs(Array.isArray(data.suggested_pairs) ? data.suggested_pairs : []);
      setMkvmergeAvailable(Boolean(data.mkvmerge_available));
    } catch {
      // Non-fatal; users can still paste paths manually.
    }
  }, []);

  useEffect(() => {
    void loadCandidates();
  }, [loadCandidates]);

  useEffect(() => {
    if (joinJob?.status !== 'running') return;
    const timer = window.setInterval(async () => {
      try {
        const res = await fetch(`/join/status/${encodeURIComponent(joinJob.job_id)}`);
        if (!res.ok) return;
        const data = await res.json() as JoinJobStatus;
        setJoinJob(data);
        if (data.status !== 'running') {
          window.clearInterval(timer);
          if (data.status === 'completed') void loadCandidates();
        }
      } catch {
        // Retry on next tick.
      }
    }, 1500);
    return () => window.clearInterval(timer);
  }, [joinJob?.job_id, joinJob?.status, loadCandidates]);

  const inspectPair = async (p1Raw?: string, p2Raw?: string) => {
    const p1 = (p1Raw ?? part1Path).trim();
    const p2 = (p2Raw ?? part2Path).trim();
    if (!p1 || !p2) {
      setError('Select or enter both Part 1 and Part 2 MKV paths.');
      return;
    }
    setInspecting(true);
    setError('');
    setSeamKey(null);
    setInspected(null);
    try {
      const res = await fetch('/join/inspect', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ part1_path: p1, part2_path: p2 }),
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || 'Could not inspect selected MKVs.');
      const result = data as InspectResult;
      setInspected(result);
      setMkvmergeAvailable(result.mkvmerge_available);
      setPart1EndMs(result.part1.duration_ms);
      setPart2StartMs(0);
      setDestinationPath(result.suggested_destination);
      setJoinMode(
        result.mkvmerge_available && result.compatibility.lossless_compatible
          ? 'mkvmerge_lossless'
          : 'ffmpeg_reencode',
      );
      const p1Start = Math.max(0, result.part1.duration_ms - WINDOW_MS);
      const p2End = Math.min(result.part2.duration_ms, WINDOW_MS);
      void fetch(`/join/waveform?source_path=${encodeURIComponent(p1)}&start_ms=${p1Start}&end_ms=${result.part1.duration_ms}&bins=180`)
        .then((r) => (r.ok ? r.json() : null))
        .then((w) => setWave1(Array.isArray(w?.peaks) ? w.peaks : []))
        .catch(() => setWave1([]));
      void fetch(`/join/waveform?source_path=${encodeURIComponent(p2)}&start_ms=0&end_ms=${p2End}&bins=180`)
        .then((r) => (r.ok ? r.json() : null))
        .then((w) => setWave2(Array.isArray(w?.peaks) ? w.peaks : []))
        .catch(() => setWave2([]));
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Inspection failed.');
    } finally {
      setInspecting(false);
    }
  };

  const p1WinStart = inspected ? Math.max(0, inspected.part1.duration_ms - WINDOW_MS) : 0;
  const p1WinEnd = inspected ? inspected.part1.duration_ms : WINDOW_MS;
  const p2WinEnd = inspected ? Math.min(inspected.part2.duration_ms, WINDOW_MS) : WINDOW_MS;

  const setCut1AtPlayhead = () => {
    const el = video1Ref.current;
    if (!el || !inspected) return;
    const abs = Math.round(p1WinStart + el.currentTime * 1000);
    setPart1EndMs(Math.max(1000, Math.min(inspected.part1.duration_ms, abs)));
  };

  const setCut2AtPlayhead = () => {
    const el = video2Ref.current;
    if (!el || !inspected) return;
    const abs = Math.round(el.currentTime * 1000);
    setPart2StartMs(Math.max(0, Math.min(inspected.part2.duration_ms - 1000, abs)));
  };

  const startJoin = async () => {
    if (!inspected || !destinationPath.trim()) return;
    const trimmedP1 = inspected.part1.duration_ms - part1EndMs;
    const combinedMs = part1EndMs + (inspected.part2.duration_ms - part2StartMs);
    if (
      !window.confirm(
        `Join Part 1 + Part 2 into:\n${destinationPath}\n\n` +
        `Mode: ${joinMode === 'mkvmerge_lossless' ? 'Lossless MKVToolNix (fast, keeps TrueHD/DTS-HD/PGS/chapters)' : 'Frame-Exact FFmpeg Re-encode'}\n` +
        `Trimmed tail of Part 1: ${(trimmedP1 / 1000).toFixed(1)}s · Trimmed intro of Part 2: ${(part2StartMs / 1000).toFixed(1)}s\n` +
        `Estimated length: ${fmtTime(combinedMs)}\n\n` +
        'Original Part 1 and Part 2 files are never modified or deleted.',
      )
    ) {
      return;
    }
    setError('');
    try {
      const res = await fetch('/join/execute', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          part1_path: inspected.part1.path,
          part2_path: inspected.part2.path,
          destination_path: destinationPath.trim(),
          part1_end_ms: part1EndMs < inspected.part1.duration_ms ? part1EndMs : null,
          part2_start_ms: part2StartMs,
          mode: joinMode,
          confirm_join: true,
        }),
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || 'Could not start join.');
      setJoinJob(data as JoinJobStatus);
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Could not start join.');
    }
  };

  const previewUrl = (mode: 'part1_tail' | 'part2_head' | 'seam') => {
    if (!inspected) return '';
    const params = new URLSearchParams({
      part1_path: inspected.part1.path,
      part2_path: inspected.part2.path,
      mode,
      part1_end_ms: String(part1EndMs),
      part2_start_ms: String(part2StartMs),
      window_ms: String(WINDOW_MS),
    });
    return `/join/preview?${params.toString()}`;
  };

  return (
    <div className="h-full overflow-auto space-y-6">
      <div className="flex flex-wrap items-start justify-between gap-4">
        <div>
          <h2 className="text-3xl font-bold heading-gradient mb-1">Join Multi-Part Movie</h2>
          <p className="text-sm text-[var(--text-muted)]">
            Visually trim the end of Part 1 and start of Part 2, preview the exact transition seam, and join cleanly into one MKV before Family Planning or HandBrake.
          </p>
        </div>
        <button type="button" className="btn btn-secondary text-xs" onClick={() => void loadCandidates()}>
          Refresh Staged MKVs
        </button>
      </div>

      {error && (
        <div className="rounded-xl border border-red-400/40 bg-red-500/15 p-3 text-sm text-red-100">
          {error}
        </div>
      )}

      {pairs.length > 0 && (
        <div className="rounded-xl border border-cyan-500/35 bg-cyan-500/10 p-4 space-y-2">
          <div className="text-sm font-semibold text-cyan-100">Detected Multi-Part Pairs</div>
          <div className="flex flex-wrap gap-2">
            {pairs.map((pair) => (
              <button
                key={`${pair.part1_path}:${pair.part2_path}`}
                type="button"
                className="btn btn-secondary text-xs"
                onClick={() => {
                  setPart1Path(pair.part1_path);
                  setPart2Path(pair.part2_path);
                  void inspectPair(pair.part1_path, pair.part2_path);
                }}
              >
                Load {pair.label} (Part 1 + Part 2)
              </button>
            ))}
          </div>
        </div>
      )}

      <div className="rounded-xl border border-[var(--border-color)] bg-[var(--bg-secondary)]/70 p-4 space-y-4">
        <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">
          <div className="space-y-2">
            <label className="text-xs font-semibold text-white">Part 1 MKV (Disc 1 / Side A)</label>
            <select
              className="w-full rounded-lg bg-[var(--bg-primary)] border border-[var(--border-color)] p-2 text-xs text-white"
              value={candidates.some((c) => c.path === part1Path) ? part1Path : ''}
              onChange={(e) => setPart1Path(e.target.value)}
            >
              <option value="">Choose from staging…</option>
              {candidates.map((c) => (
                <option key={c.path} value={c.path}>{c.name} ({fmtSize(c.size_bytes)})</option>
              ))}
            </select>
            <input
              type="text"
              placeholder="Or paste full path to Part 1 MKV"
              value={part1Path}
              onChange={(e) => setPart1Path(e.target.value)}
              className="w-full rounded-lg bg-[var(--bg-tertiary)] border border-[var(--border-color)] px-3 py-2 text-xs text-white"
            />
          </div>
          <div className="space-y-2">
            <label className="text-xs font-semibold text-white">Part 2 MKV (Disc 2 / Side B)</label>
            <select
              className="w-full rounded-lg bg-[var(--bg-primary)] border border-[var(--border-color)] p-2 text-xs text-white"
              value={candidates.some((c) => c.path === part2Path) ? part2Path : ''}
              onChange={(e) => setPart2Path(e.target.value)}
            >
              <option value="">Choose from staging…</option>
              {candidates.map((c) => (
                <option key={c.path} value={c.path}>{c.name} ({fmtSize(c.size_bytes)})</option>
              ))}
            </select>
            <input
              type="text"
              placeholder="Or paste full path to Part 2 MKV"
              value={part2Path}
              onChange={(e) => setPart2Path(e.target.value)}
              className="w-full rounded-lg bg-[var(--bg-tertiary)] border border-[var(--border-color)] px-3 py-2 text-xs text-white"
            />
          </div>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <button
            type="button"
            className="btn btn-primary text-sm"
            disabled={inspecting || !part1Path.trim() || !part2Path.trim()}
            onClick={() => void inspectPair()}
          >
            {inspecting ? 'Inspecting…' : 'Inspect & Open Visual Timeline'}
          </button>
          <button
            type="button"
            className="btn btn-secondary text-xs"
            onClick={() => {
              setPart1Path(part2Path);
              setPart2Path(part1Path);
              setInspected(null);
            }}
          >
            Swap Part 1 / Part 2
          </button>
          <span className={`text-xs ${mkvmergeAvailable ? 'text-emerald-200' : 'text-amber-200'}`}>
            {mkvmergeAvailable
              ? 'MKVToolNix (mkvmerge) ready for lossless joining'
              : 'MKVToolNix not found — install in Settings for lossless joins (FFmpeg re-encode still works)'}
          </span>
        </div>
      </div>

      {inspected && (
        <>
          <div className="grid grid-cols-1 md:grid-cols-2 gap-3 text-xs">
            {[
              ['Part 1', inspected.part1],
              ['Part 2', inspected.part2],
            ].map(([label, part]) => {
              const info = part as StreamPartInfo;
              return (
                <div key={label as string} className="rounded-lg border border-[var(--border-color)] bg-black/20 p-3 space-y-1">
                  <div className="font-semibold text-white">{label as string}: {info.name}</div>
                  <div className="text-[var(--text-muted)]">
                    {fmtTime(info.duration_ms)} · {fmtSize(info.size_bytes)} · {info.video.codec_name} {info.video.width}x{info.video.height} · {info.audio.length} audio · {info.subtitle_count} subs
                  </div>
                </div>
              );
            })}
          </div>
          {inspected.compatibility.warnings.length > 0 && (
            <div className="rounded-lg border border-amber-400/40 bg-amber-500/15 p-3 text-xs text-amber-100 space-y-1">
              {inspected.compatibility.warnings.map((w) => (
                <div key={w}>⚠ {w}</div>
              ))}
            </div>
          )}

          <div className="grid grid-cols-1 xl:grid-cols-2 gap-4">
            <div className="rounded-xl border border-[var(--border-color)] bg-[var(--bg-secondary)]/70 p-4 space-y-3">
              <div className="flex items-center justify-between gap-2">
                <h3 className="font-semibold text-white">End of Part 1 (last 60s)</h3>
                <span className="font-mono text-xs text-amber-200">
                  Cut end: {fmtTime(part1EndMs)} ({((inspected.part1.duration_ms - part1EndMs) / 1000).toFixed(1)}s trimmed)
                </span>
              </div>
              <video
                ref={video1Ref}
                controls
                preload="metadata"
                src={previewUrl('part1_tail')}
                className="w-full rounded-lg bg-black aspect-video"
              />
              <WaveformBar
                peaks={wave1}
                windowStartMs={p1WinStart}
                windowEndMs={p1WinEnd}
                cutMs={part1EndMs}
                cutSide="tail"
                onSeek={(absMs) => {
                  if (video1Ref.current) video1Ref.current.currentTime = Math.max(0, (absMs - p1WinStart) / 1000);
                }}
              />
              <div className="flex flex-wrap items-center gap-1.5 text-xs">
                <button type="button" className="btn btn-primary text-xs py-1 px-2" onClick={setCut1AtPlayhead}>
                  Set Cut End @ Playhead
                </button>
                <button type="button" className="btn btn-secondary text-xs py-1 px-2" onClick={() => setPart1EndMs(inspected.part1.duration_ms)}>
                  Keep Full Part 1
                </button>
                {[-1000, -200, 200, 1000].map((delta) => (
                  <button
                    key={delta}
                    type="button"
                    className="btn btn-secondary text-xs py-1 px-1.5 font-mono"
                    onClick={() => setPart1EndMs((cur) => Math.max(1000, Math.min(inspected.part1.duration_ms, cur + delta)))}
                  >
                    {delta > 0 ? `+${delta / 1000}s` : `${delta / 1000}s`}
                  </button>
                ))}
              </div>
            </div>

            <div className="rounded-xl border border-[var(--border-color)] bg-[var(--bg-secondary)]/70 p-4 space-y-3">
              <div className="flex items-center justify-between gap-2">
                <h3 className="font-semibold text-white">Start of Part 2 (first 60s)</h3>
                <span className="font-mono text-xs text-amber-200">
                  Cut start: {fmtTime(part2StartMs)} ({(part2StartMs / 1000).toFixed(1)}s trimmed)
                </span>
              </div>
              <video
                ref={video2Ref}
                controls
                preload="metadata"
                src={previewUrl('part2_head')}
                className="w-full rounded-lg bg-black aspect-video"
              />
              <WaveformBar
                peaks={wave2}
                windowStartMs={0}
                windowEndMs={p2WinEnd}
                cutMs={part2StartMs}
                cutSide="head"
                onSeek={(absMs) => {
                  if (video2Ref.current) video2Ref.current.currentTime = Math.max(0, absMs / 1000);
                }}
              />
              <div className="flex flex-wrap items-center gap-1.5 text-xs">
                <button type="button" className="btn btn-primary text-xs py-1 px-2" onClick={setCut2AtPlayhead}>
                  Set Cut Start @ Playhead
                </button>
                <button type="button" className="btn btn-secondary text-xs py-1 px-2" onClick={() => setPart2StartMs(0)}>
                  Keep From 0:00
                </button>
                {[-1000, -200, 200, 1000].map((delta) => (
                  <button
                    key={delta}
                    type="button"
                    className="btn btn-secondary text-xs py-1 px-1.5 font-mono"
                    onClick={() => setPart2StartMs((cur) => Math.max(0, Math.min(inspected.part2.duration_ms - 1000, cur + delta)))}
                  >
                    {delta > 0 ? `+${delta / 1000}s` : `${delta / 1000}s`}
                  </button>
                ))}
              </div>
            </div>
          </div>

          <div className="rounded-xl border border-violet-500/35 bg-violet-500/10 p-4 space-y-3">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div>
                <h3 className="font-semibold text-white">Preview Join Seam (5s before cut → 5s after cut)</h3>
                <p className="text-xs text-[var(--text-muted)]">Watch the exact transition between Part 1 and Part 2 before writing the joined MKV.</p>
              </div>
              <button
                type="button"
                className="btn btn-primary text-xs"
                onClick={() => setSeamKey(`${part1EndMs}:${part2StartMs}:${Date.now()}`)}
              >
                Preview Join Seam (10s)
              </button>
            </div>
            {seamKey && (
              <video
                key={seamKey}
                controls
                autoPlay
                src={previewUrl('seam')}
                className="w-full max-w-2xl rounded-lg bg-black aspect-video"
              />
            )}
          </div>

          <div className="rounded-xl border border-[var(--border-color)] bg-[var(--bg-secondary)]/70 p-4 space-y-3">
            <h3 className="font-semibold text-white">Join &amp; Verify in Staging</h3>
            <div className="grid grid-cols-1 lg:grid-cols-2 gap-3 text-xs">
              <label className="space-y-1">
                <span className="text-[var(--text-muted)]">Output MKV path (never overwrites existing files)</span>
                <input
                  type="text"
                  value={destinationPath}
                  onChange={(e) => setDestinationPath(e.target.value)}
                  className="w-full rounded-lg bg-[var(--bg-tertiary)] border border-[var(--border-color)] px-3 py-2 text-white"
                />
              </label>
              <label className="space-y-1">
                <span className="text-[var(--text-muted)]">Join Engine</span>
                <select
                  value={joinMode}
                  onChange={(e) => setJoinMode(e.target.value as 'mkvmerge_lossless' | 'ffmpeg_reencode')}
                  className="w-full rounded-lg bg-[var(--bg-primary)] border border-[var(--border-color)] px-3 py-2 text-white"
                >
                  <option value="mkvmerge_lossless" disabled={!mkvmergeAvailable}>
                    Lossless MKVToolNix (fastest, keeps TrueHD / DTS-HD / PGS / chapters){!mkvmergeAvailable ? ' — install MKVToolNix first' : ''}
                  </option>
                  <option value="ffmpeg_reencode">
                    Frame-Exact FFmpeg Re-encode (exact seam cut / mismatched codecs)
                  </option>
                </select>
              </label>
            </div>
            <p className="text-xs text-[var(--text-muted)]">
              Original Part 1 and Part 2 MKVs are never modified or deleted. MKVToolNix cuts on the nearest keyframe when trimming; choose FFmpeg re-encode if you need frame-accurate cuts.
            </p>
            <div className="flex flex-wrap items-center gap-3">
              <button
                type="button"
                className="btn btn-primary"
                disabled={joinJob?.status === 'running' || !destinationPath.trim()}
                onClick={() => void startJoin()}
              >
                {joinJob?.status === 'running' ? 'Joining…' : 'Join Parts Now'}
              </button>
              <span className="text-xs text-[var(--text-muted)]">
                Estimated output length: {fmtTime(part1EndMs + (inspected.part2.duration_ms - part2StartMs))}
              </span>
            </div>
            {joinJob && (
              <div className={`rounded-lg border p-3 text-xs space-y-2 ${
                joinJob.status === 'completed'
                  ? 'border-emerald-400/40 bg-emerald-500/15 text-emerald-100'
                  : joinJob.status === 'failed'
                    ? 'border-red-400/40 bg-red-500/15 text-red-100'
                    : 'border-sky-400/40 bg-sky-500/15 text-sky-100'
              }`}>
                <div className="flex items-center justify-between gap-2">
                  <span className="font-semibold">{joinJob.stage}</span>
                  <span className="font-mono font-bold">{joinJob.progress_pct.toFixed(0)}%</span>
                </div>
                {joinJob.status === 'running' && (
                  <div className="h-2 w-full overflow-hidden rounded bg-black/30">
                    <div className="h-full bg-cyan-400 transition-all" style={{ width: `${joinJob.progress_pct}%` }} />
                  </div>
                )}
                {joinJob.status === 'completed' && (
                  <div>
                    Saved verified MKV: <code className="select-all">{joinJob.destination_path}</code>
                    {joinJob.duration_ms ? ` · ${fmtTime(joinJob.duration_ms)}` : ''}
                    {joinJob.size_bytes ? ` · ${fmtSize(joinJob.size_bytes)}` : ''}
                  </div>
                )}
                {joinJob.error && <div>{joinJob.error}</div>}
              </div>
            )}
          </div>
        </>
      )}
    </div>
  );
};

export default MultiPartJoinView;
