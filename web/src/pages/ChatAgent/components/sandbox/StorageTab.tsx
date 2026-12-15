import { ChevronDown, ChevronRight } from 'lucide-react';
import { useTranslation } from 'react-i18next'; // DALTON-HOOK(sandbox-i18n)
import { ListEmpty } from '@/components/mcp/McpPrimitives';
import type { SandboxStats } from './sandboxTypes';

interface StorageTabProps {
  stats: SandboxStats;
  showDirBreakdown: boolean;
  onToggleBreakdown: () => void;
}

export function StorageTab({ stats, showDirBreakdown, onToggleBreakdown }: StorageTabProps) {
  const { t } = useTranslation(); // DALTON-HOOK(sandbox-i18n)
  const disk = stats.disk_usage;

  if (!disk) {
    return <ListEmpty>{t('filePanel:sandboxSettings.storage.unavailable')}</ListEmpty>;
  }

  // Parse use_percent for the progress bar
  const pct = parseInt(disk.use_percent, 10) || 0;

  return (
    <div className="flex flex-col gap-5">
      {/* Usage bar. Docker sets no size quota, so df(1) inside the container reports
          the host filesystem — showing it as the sandbox's disk would be a wrong number. */}
      {stats.provider === 'docker' ? (
        <div className="text-xs" style={{ color: 'var(--color-text-tertiary)' }}>
          {t('filePanel:sandboxSettings.storage.dockerNoQuota')}
        </div>
      ) : (
        <div className="flex flex-col gap-2">
          <div className="flex justify-between text-sm" style={{ color: 'var(--color-text-primary)' }}>
            <span>{t('filePanel:sandboxSettings.storage.used', { value: disk.used })}</span>
            <span>{t('filePanel:sandboxSettings.storage.available', { value: disk.available })}</span>
          </div>
          <div className="h-3 rounded-full overflow-hidden" style={{ backgroundColor: 'var(--color-bg-card)' }}>
            <div
              className="h-full rounded-full transition-all"
              style={{
                width: `${pct}%`,
                backgroundColor: pct > 80 ? 'var(--color-loss)' : 'var(--color-accent-primary)',
              }}
            />
          </div>
          <div className="flex justify-between text-xs" style={{ color: 'var(--color-text-tertiary)' }}>
            <span>{t('filePanel:sandboxSettings.storage.percentUsed', { value: disk.use_percent })}</span>
            <span>{t('filePanel:sandboxSettings.storage.total', { value: disk.total })}</span>
          </div>
        </div>
      )}

      {/* Directory breakdown toggle — DALTON-HOOK(sandbox-i18n) */}
      {stats.directory_breakdown && stats.directory_breakdown.length > 0 && (
        <div>
          <button
            onClick={onToggleBreakdown}
            className="flex items-center gap-1.5 text-sm transition-colors hover:opacity-80"
            style={{ color: 'var(--color-text-secondary)' }}
          >
            {showDirBreakdown ? <ChevronDown className="h-4 w-4" /> : <ChevronRight className="h-4 w-4" />}
            {t('filePanel:sandboxSettings.storage.details', { count: stats.directory_breakdown.length })}
          </button>

          {showDirBreakdown && (
            <div className="mt-3 flex flex-col gap-1">
              {stats.directory_breakdown.map((d) => (
                <div
                  key={d.path}
                  className="flex justify-between py-1.5 px-3 rounded text-sm"
                  style={{ backgroundColor: 'var(--color-bg-card)' }}
                >
                  <span className="font-mono truncate" style={{ color: 'var(--color-text-primary)' }}>{d.path}/</span>
                  <span className="shrink-0 ml-4" style={{ color: 'var(--color-text-tertiary)' }}>{d.size}</span>
                </div>
              ))}
            </div>
          )}
        </div>
      )}
    </div>
  );
}
