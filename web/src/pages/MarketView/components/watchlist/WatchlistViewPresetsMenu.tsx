import React, { useRef, useState } from 'react';
import { Bookmark, Check, Plus, RefreshCw, Trash2 } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { Popover, PopoverContent, PopoverTrigger } from '@/components/ui/popover';
import { focusIsLost } from '@/lib/inputModality';
import type { WatchlistViewPreset } from '@/lib/dalton/watchlist';

export interface WatchlistViewPresetsMenuProps {
  views: readonly WatchlistViewPreset[];
  activeViewId: string | null;
  busy?: boolean;
  onSelectView: (view: WatchlistViewPreset) => void;
  onCreateView: (name: string) => Promise<boolean>;
  onUpdateActiveView: () => Promise<void>;
  onDeleteView: (view: WatchlistViewPreset) => void | Promise<void>;
  triggerRef?: React.RefObject<HTMLButtonElement | null>;
}

export function WatchlistViewPresetsMenu({
  views,
  activeViewId,
  busy = false,
  onSelectView,
  onCreateView,
  onUpdateActiveView,
  onDeleteView,
  triggerRef: externalTriggerRef,
}: WatchlistViewPresetsMenuProps): React.ReactElement {
  const { t } = useTranslation();
  const [open, setOpen] = useState(false);
  const [draftName, setDraftName] = useState('');
  const localTriggerRef = useRef<HTMLButtonElement>(null);
  const triggerRef = externalTriggerRef ?? localTriggerRef;
  const pickedViewRef = useRef(false);
  const deletingViewRef = useRef(false);

  // Inside the phone More menu, picking a preset hands focus back to this
  // button so the next key press starts from here, unless another control
  // (the Columns panel opened during the exit animation) already holds it.
  // When closing to open the delete confirmation dialog, skip autofocus so
  // the dialog owns focus.
  const handleCloseAutoFocus = (event: Event) => {
    const deleting = deletingViewRef.current;
    deletingViewRef.current = false;
    if (deleting) {
      event.preventDefault();
      return;
    }
    const picked = pickedViewRef.current;
    pickedViewRef.current = false;
    const trigger = triggerRef.current;
    if (picked && trigger?.closest('[data-slot="popover"]')) {
      event.preventDefault();
      if (focusIsLost()) trigger.focus();
    }
  };

  const activeView = views.find((v) => v.view_id === activeViewId) ?? null;

  const handleSaveNew = async (e: React.FormEvent) => {
    e.preventDefault();
    const trimmed = draftName.trim();
    if (!trimmed || busy) return;
    const ok = await onCreateView(trimmed);
    if (ok) {
      setDraftName('');
    }
  };

  return (
    <Popover open={open} onOpenChange={setOpen}>
      <PopoverTrigger asChild>
        <button
          ref={triggerRef}
          type="button"
          data-testid="watchlist-presets-button"
          aria-label={t('marketView:watchlist.presets.button')}
          className="inline-flex items-center gap-1.5 px-2.5 py-1.5 rounded-md text-xs font-medium border transition-colors hover:bg-(--color-bg-hover)"
          style={{
            backgroundColor: activeView ? 'var(--color-bg-hover)' : 'var(--color-bg-card)',
            borderColor: 'var(--color-border-muted)',
            color: 'var(--color-text-secondary)',
          }}
        >
          <Bookmark className="h-3.5 w-3.5" />
          <span className="max-w-[110px] truncate">
            {activeView ? activeView.name : t('marketView:watchlist.presets.button')}
          </span>
        </button>
      </PopoverTrigger>

      <PopoverContent
        align="end"
        sideOffset={6}
        onCloseAutoFocus={handleCloseAutoFocus}
        collisionPadding={8}
        aria-label={t('marketView:watchlist.presets.title')}
        // DALTON-HOOK(mobile-web): cap height and allow scroll only below md so desktop menu stays unconstrained
        className="w-64 max-w-[calc(100vw-16px)] max-md:max-h-(--radix-popover-content-available-height) max-md:overflow-y-auto rounded-lg p-2.5 shadow-lg space-y-2"
        style={{
          backgroundColor: 'var(--color-bg-elevated)',
          borderColor: 'var(--color-border-muted)',
        }}
      >
          <div
            className="flex items-center justify-between pb-1.5 border-b"
            style={{ borderColor: 'var(--color-border-muted)' }}
          >
            <span className="text-xs font-medium" style={{ color: 'var(--color-text-primary)' }}>
              {t('marketView:watchlist.presets.title')}
            </span>
            {activeView && (
              // DALTON-HOOK(ui-contrast): use high-contrast secondary text token instead of --color-accent-light on light surfaces
              <button
                type="button"
                disabled={busy}
                onClick={() => void onUpdateActiveView()}
                className="inline-flex items-center gap-1 text-[11px] hover:underline disabled:opacity-50"
                style={{ color: 'var(--color-text-secondary)' }}
              >
                <RefreshCw className="h-3 w-3" />
                {t('marketView:watchlist.presets.updateCurrent')}
              </button>
            )}
          </div>

          <div className="flex flex-col gap-1 max-h-48 overflow-y-auto">
            {views.length === 0 ? (
              <p className="text-[11px] px-1.5 py-1" style={{ color: 'var(--color-text-tertiary)' }}>
                {t('marketView:watchlist.presets.empty')}
              </p>
            ) : (
              views.map((view) => {
                const isActive = view.view_id === activeViewId;
                return (
                  <div
                    key={view.view_id}
                    className="flex items-center justify-between gap-2 px-1.5 rounded text-xs hover:bg-(--color-bg-hover)"
                  >
                    <button
                      type="button"
                      data-testid={`watchlist-preset-item-${view.view_id}`}
                      onClick={() => {
                        pickedViewRef.current = true;
                        onSelectView(view);
                        setOpen(false);
                      }}
                      className="flex items-center gap-1.5 min-w-0 min-h-9 md:min-h-7 py-1 flex-1 text-left"
                      style={{ color: 'var(--color-text-primary)' }}
                    >
                      {/* DALTON-HOOK(ui-contrast): use --color-accent-primary instead of --color-accent-light for higher contrast on the light theme */}
                      <span className="w-3.5 shrink-0 flex items-center justify-center">
                        {isActive && <Check className="h-3 w-3" style={{ color: 'var(--color-accent-primary)' }} />}
                      </span>
                      <span className="truncate">{view.name}</span>
                    </button>
                    <button
                      type="button"
                      disabled={busy}
                      aria-label={t('marketView:watchlist.presets.deleteAria', { name: view.name })}
                      onClick={(e) => {
                        e.stopPropagation();
                        deletingViewRef.current = true;
                        setOpen(false);
                        void onDeleteView(view);
                      }}
                      className="inline-flex h-9 w-9 md:h-7 md:w-7 shrink-0 items-center justify-center rounded opacity-60 hover:opacity-100 hover:bg-(--color-bg-hover) disabled:opacity-30"
                      style={{ color: 'var(--color-text-tertiary)' }}
                    >
                      <Trash2 className="h-3.5 w-3.5 md:h-3 md:w-3" />
                    </button>
                  </div>
                );
              })
            )}
          </div>

          <form
            onSubmit={handleSaveNew}
            className="pt-2 border-t flex items-center gap-1.5"
            style={{ borderColor: 'var(--color-border-muted)' }}
          >
            {/* DALTON-HOOK(mobile-web): mobile-only h-9 / 16px input and button sizing; desktop matches original layout */}
            <input
              type="text"
              data-testid="watchlist-preset-name-input"
              value={draftName}
              onChange={(e) => setDraftName(e.target.value)}
              maxLength={80}
              placeholder={t('marketView:watchlist.presets.namePlaceholder')}
              className="flex-1 min-w-0 h-9 md:h-auto px-2 py-1 text-base md:text-xs placeholder:text-xs rounded border focus:outline-none"
              style={{
                backgroundColor: 'var(--color-bg-input)',
                borderColor: 'var(--color-border-muted)',
                color: 'var(--color-text-primary)',
              }}
            />
            <button
              type="submit"
              data-testid="watchlist-preset-save-btn"
              disabled={busy || !draftName.trim()}
              className="inline-flex items-center justify-center gap-1 h-9 md:h-auto px-2 py-1 rounded text-xs font-medium disabled:opacity-50 shrink-0"
              style={{
                backgroundColor: 'var(--color-btn-primary-bg)',
                color: 'var(--color-btn-primary-text)',
              }}
            >
              <Plus className="h-3 w-3" />
              <span>{t('marketView:watchlist.presets.saveNew')}</span>
            </button>
          </form>
      </PopoverContent>
    </Popover>
  );
}
