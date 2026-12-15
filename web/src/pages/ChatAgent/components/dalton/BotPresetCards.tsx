/**
 * One-click bot creation presets declared by enabled plugins
 * (`extensions["ai.dalton"]["bot_presets"]`), surfaced via `useCapabilities()`.
 */
import { useEffect, useRef, useState, type RefObject } from 'react';
import { useTranslation } from 'react-i18next';
import { ArrowRight } from 'lucide-react';
import { Loader } from '@/components/ui/loader';
import { botRefusal } from '@/api/botRefusal';
import { apiErrorReason } from '@/api/errors';
import {
  useCapabilities,
  type BotPreset,
  type BotPresetLocalizedText,
} from '@/hooks/useCapabilities';
import type { Bot, BotCreate, BotNameSuggestion } from '@/types/bots';
import {
  DEFAULT_BOT_SETUP,
  botCreateBody,
  type BotDraft,
  type BotSetup,
} from '../bots/createBot/draft';
import { FIELD_LABEL } from '../bots/createBot/layout';

export function pickPresetText(
  map: BotPresetLocalizedText,
  language: string,
): string {
  return (language.toLowerCase().startsWith('zh') ? map['zh-CN'] : map['en-US']).trim();
}

export function presetToBotDraft(preset: BotPreset, language: string): BotDraft {
  return {
    ...DEFAULT_BOT_SETUP,
    workStyle: preset.work_style ?? DEFAULT_BOT_SETUP.workStyle,
    replyStyle: preset.reply_style ?? DEFAULT_BOT_SETUP.replyStyle,
    name: pickPresetText(preset.name, language),
    handle: preset.handle,
    description: pickPresetText(preset.description, language),
  };
}

interface UseBotPresetCreationArgs {
  busy: boolean;
  step: 'describe' | 'name';
  handleRef: RefObject<HTMLInputElement | null>;
  createBot: (body: BotCreate) => Promise<Bot>;
  onCreated: (bot: Bot) => void;
  onHandleTaken: (handle: string) => void;
  setLearns: (learns: boolean) => void;
  setDescription: (description: string) => void;
  setSetup: (setup: BotSetup) => void;
  fillName: (suggestion: BotNameSuggestion | undefined) => void;
  setStep: (step: 'describe' | 'name') => void;
}

export function useBotPresetCreation({
  busy,
  step,
  handleRef,
  createBot,
  onCreated,
  onHandleTaken,
  setLearns,
  setDescription,
  setSetup,
  fillName,
  setStep,
}: UseBotPresetCreationArgs) {
  const { i18n, t } = useTranslation();
  const [creatingId, setCreatingId] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const pendingFocusHandleRef = useRef(false);

  useEffect(() => {
    if (step === 'name' && pendingFocusHandleRef.current) {
      pendingFocusHandleRef.current = false;
      handleRef.current?.focus();
    }
  }, [step, handleRef]);

  const createFromPreset = async (preset: BotPreset) => {
    if (busy || creatingId) return;
    const draft = presetToBotDraft(preset, i18n.language);
    setCreatingId(preset.id);
    setError(null);
    try {
      const bot = await createBot(botCreateBody(draft));
      onCreated(bot);
    } catch (err) {
      const refusal = botRefusal(err);
      if (refusal?.field === 'handle') {
        const { name, handle, description, ...presetSetup } = draft;
        setLearns(!description);
        setDescription(description ?? '');
        setSetup(presetSetup);
        fillName({ name, handle });
        onHandleTaken(handle);
        pendingFocusHandleRef.current = true;
        setStep('name');
      } else {
        setError(apiErrorReason(err, t) ?? t('bots:create.failed'));
      }
    } finally {
      setCreatingId(null);
    }
  };

  return { creatingId, error, createFromPreset };
}

interface BotPresetCardsProps {
  disabled: boolean;
  creatingId: string | null;
  error: string | null;
  onSelect: (preset: BotPreset) => void;
}

export function BotPresetCards({
  disabled,
  creatingId,
  error,
  onSelect,
}: BotPresetCardsProps) {
  const { t, i18n } = useTranslation();
  const { botPresets = [] } = useCapabilities();

  if (botPresets.length === 0) return null;

  return (
    <div className="mb-2 flex flex-col gap-1.5">
      <span className={FIELD_LABEL} style={{ color: 'var(--color-text-primary)' }}>
        {t('bots:create.presetsLabel')}
      </span>
      <div
        className="flex flex-col gap-1.5"
        role="group"
        aria-label={t('bots:create.presetsLabel')}
      >
        {botPresets.map((preset) => {
          const name = pickPresetText(preset.name, i18n.language);
          const summary = pickPresetText(preset.summary, i18n.language);
          const isCreating = creatingId === preset.id;
          return (
            <button
              key={preset.id}
              type="button"
              disabled={disabled}
              aria-busy={isCreating || undefined}
              onClick={() => onSelect(preset)}
              className="press group flex min-h-9 w-full items-center gap-3 rounded-lg border px-3 py-2.5 text-left transition-colors hover:bg-(--color-bg-hover) disabled:cursor-not-allowed disabled:opacity-50"
              style={{ borderColor: 'var(--color-border-muted)' }}
            >
              <span className="flex min-w-0 flex-1 flex-col gap-0.5">
                <span className="flex flex-wrap items-baseline gap-x-2 gap-y-0.5">
                  <span
                    className="text-[0.8125rem] font-medium"
                    style={{ color: 'var(--color-text-primary)' }}
                  >
                    {name}
                  </span>
                  <span
                    className="font-mono text-xs"
                    style={{ color: 'var(--color-text-tertiary)' }}
                  >
                    @{preset.handle}
                  </span>
                </span>
                {summary && (
                  <span
                    className="text-xs leading-relaxed"
                    style={{ color: 'var(--color-text-tertiary)' }}
                  >
                    {summary}
                  </span>
                )}
              </span>
              <span
                className="inline-flex shrink-0 items-center gap-1 text-xs font-medium"
                style={{ color: 'var(--color-text-secondary)' }}
              >
                {isCreating ? (
                  <>
                    <Loader size={12} className="text-(--color-accent-primary)" />
                    {t('bots:create.creating')}
                  </>
                ) : (
                  <>
                    {t('bots:create.presetCreate')}
                    <ArrowRight
                      aria-hidden="true"
                      className="h-3.5 w-3.5 transition-transform group-hover:translate-x-0.5"
                      style={{ color: 'var(--color-text-tertiary)' }}
                    />
                  </>
                )}
              </span>
            </button>
          );
        })}
      </div>
      {error && (
        <p role="alert" className="text-[0.8125rem]" style={{ color: 'var(--color-loss)' }}>
          {error}
        </p>
      )}
    </div>
  );
}
