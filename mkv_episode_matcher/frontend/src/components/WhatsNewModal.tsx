import React from 'react';
import type { SettingsSectionId } from './SettingsView';
import { markWhatsNewSeen } from '../utils/whatsNew';

interface WhatsNewModalProps {
  version: string;
  onClose: () => void;
  onOpenSettingsSection: (section: SettingsSectionId) => void;
  onNavigate: (view: string) => void;
}

const WhatsNewModal: React.FC<WhatsNewModalProps> = ({
  version,
  onClose,
  onOpenSettingsSection,
  onNavigate,
}) => {
  const handleClose = () => {
    markWhatsNewSeen();
    onClose();
  };

  const handleOpenSettings = (section: SettingsSectionId) => {
    markWhatsNewSeen();
    onOpenSettingsSection(section);
    onClose();
  };

  const handleOpenView = (view: string) => {
    markWhatsNewSeen();
    onNavigate(view);
    onClose();
  };

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-black/80 backdrop-blur-sm animate-fade-in p-4"
      role="dialog"
      aria-modal="true"
      aria-labelledby="whats-new-title"
    >
      <div className="w-full max-w-2xl glass-panel rounded-2xl overflow-hidden shadow-2xl border border-[var(--glass-border)]">
        <div className="bg-gradient-to-r from-indigo-600 to-purple-600 px-6 py-5 flex items-start justify-between gap-4">
          <div>
            <div className="flex items-center gap-2">
              <h2 id="whats-new-title" className="text-2xl font-bold text-white">
                What&apos;s New in RipWeaver
              </h2>
              {version && version !== '...' && (
                <span className="rounded-full bg-white/20 px-2.5 py-0.5 text-xs font-semibold text-white">
                  v{version}
                </span>
              )}
            </div>
            <p className="text-indigo-100/90 text-sm mt-1">
              Optional API keys, fast add-ons, and workflow upgrades ready to set up.
            </p>
          </div>
          <button
            type="button"
            onClick={handleClose}
            aria-label="Close What's New dialog"
            className="text-white/80 hover:text-white text-2xl leading-none px-1"
          >
            ×
          </button>
        </div>

        <div className="p-6 space-y-3 max-h-[70vh] overflow-y-auto text-sm">
          <div className="rounded-xl border border-indigo-500/30 bg-indigo-500/10 p-4 space-y-2">
            <div className="font-semibold text-white">
              Guided Vision, Coarse-to-Fine &amp; Parents Guide Hints
            </div>
            <p className="text-xs text-[var(--text-muted)] leading-relaxed">
              Speed up Family Planning scans by targeting flagged scenes at 1 fps with a configurable
              coarse safety net. Add optional title-only lookup keys (no video or transcripts ever
              sent) or import community filter JSON files offline.
            </p>
            <div className="flex flex-wrap items-center gap-2 pt-1 text-xs">
              <button
                type="button"
                className="btn btn-primary text-xs py-1 px-2.5"
                onClick={() => handleOpenSettings('family')}
              >
                Open Family Planning Settings →
              </button>
              <a
                href="https://aistudio.google.com/app/apikey"
                target="_blank"
                rel="noopener noreferrer"
                className="text-indigo-300 underline hover:text-white"
              >
                Free Gemini Key ↗
              </a>
              <a
                href="https://www.doesthedogdie.com/account/api/terms?next=%2Fprofile"
                target="_blank"
                rel="noopener noreferrer"
                className="text-indigo-300 underline hover:text-white"
              >
                Free DoesTheDogDie Key ↗
              </a>
              <a
                href="https://www.doesthedogdie.com"
                target="_blank"
                rel="noopener noreferrer"
                className="text-amber-200 underline hover:text-white"
              >
                Powered by DoesTheDogDie.com
              </a>
              <a
                href="https://angelfin.media"
                target="_blank"
                rel="noopener noreferrer"
                className="text-indigo-300 underline hover:text-white"
              >
                AngelFin Filters (CC-BY-4.0, no key) ↗
              </a>
            </div>
          </div>

          <div className="rounded-xl border border-cyan-500/30 bg-cyan-500/10 p-4 space-y-2">
            <div className="font-semibold text-white">
              Fast Vision Scout Pre-Filter (NudeNet + SigLIP)
            </div>
            <p className="text-xs text-[var(--text-muted)] leading-relaxed">
              Pre-scan movies quickly and send only flagged windows to Qwen Vision. Install the
              lightweight local NudeNet CPU runtime (~25 MB, isolated venv) or point to an external
              GPU server (<code className="text-cyan-200">:11442</code>) running NudeNet + SigLIP.
            </p>
            <div className="flex flex-wrap items-center gap-2 pt-1 text-xs">
              <button
                type="button"
                className="btn btn-secondary text-xs py-1 px-2.5"
                onClick={() => handleOpenSettings('family')}
              >
                Install Local Scout →
              </button>
              <button
                type="button"
                className="btn btn-secondary text-xs py-1 px-2.5"
                onClick={() => handleOpenSettings('external-ai')}
              >
                External GPU Settings →
              </button>
            </div>
          </div>

          <div className="rounded-xl border border-emerald-500/30 bg-emerald-500/10 p-4 space-y-2">
            <div className="font-semibold text-white">
              Visual Multi-Part Movie Joiner &amp; 1-Click Tool Installer
            </div>
            <p className="text-xs text-[var(--text-muted)] leading-relaxed">
              Losslessly join 2-disc movies (with <code className="text-emerald-200">mkvmerge</code>
              ) using side-by-side seam previews and waveform cut markers. On Windows, install all
              missing core tools in one click.
            </p>
            <div className="flex flex-wrap items-center gap-2 pt-1 text-xs">
              <button
                type="button"
                className="btn btn-secondary text-xs py-1 px-2.5"
                onClick={() => handleOpenView('multipart-join')}
              >
                Open Join Multi-Part →
              </button>
              <button
                type="button"
                className="btn btn-secondary text-xs py-1 px-2.5"
                onClick={() => handleOpenSettings('tools')}
              >
                Install / Check Tools →
              </button>
            </div>
          </div>

          <div className="rounded-xl border border-[var(--border-color)] bg-[var(--bg-tertiary)]/30 p-4 space-y-1">
            <div className="font-semibold text-white">Faster Editing &amp; Navigation</div>
            <p className="text-xs text-[var(--text-muted)] leading-relaxed">
              Click any orange <strong className="text-amber-300">A</strong> or purple{' '}
              <strong className="text-fuchsia-300">V</strong> bar directly on the Family Review
              timeline to select it—even while filtered—and jump straight to any section using the
              new left-hand sidebar inside <strong className="text-white">System Configuration</strong>.
            </p>
          </div>
        </div>

        <div className="px-6 py-4 border-t border-[var(--border-color)] flex flex-wrap items-center justify-between gap-3 bg-black/20">
          <span className="text-xs text-[var(--text-muted)]">
            Don&apos;t show again for this update · Reopen anytime via &ldquo;What&apos;s new&rdquo; in the sidebar.
          </span>
          <button type="button" className="btn btn-primary px-5 py-1.5 text-sm" onClick={handleClose}>
            Got it
          </button>
        </div>
      </div>
    </div>
  );
};

export default WhatsNewModal;
