import { useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import {
  ArrowUpRight,
  ChevronDown,
  ChevronRight,
  ThumbsDown,
  ThumbsUp,
} from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { Link } from 'react-router';
import { Button } from '@/components/ui/button';
import { Disclosure } from '@/components/ui/Disclosure';
import { SegmentedControl } from '@/components/ui/segmented-control';
import { TagBadge } from '@/components/mcp/McpPrimitives';
import {
  DaltonInlineNotice,
  DaltonItemRow,
  DaltonKeyValueList,
  DaltonLoadingRow,
  DaltonRefreshButton,
  DaltonSettingsCard,
  DaltonStatusBadge,
} from '@/components/dalton/primitives';
import { useLocale } from '@/hooks/useLocale';
import { withCopy } from '@/i18n';
import { formatTimestamp } from '@/lib/format';
import { queryKeys } from '@/lib/queryKeys';
import {
  fetchDaltonFeedback,
  type DaltonFeedbackItem,
} from '@/pages/Settings/utils/daltonApi';

type FeedbackFilter = 'thumbs_down' | 'all';

const COMMENT_COLLAPSE_LENGTH = 120;

function isLongComment(comment: string): boolean {
  return comment.length > COMMENT_COLLAPSE_LENGTH || comment.includes('\n');
}

/**
 * Admin-only read-only list of conversation thumbs up/down feedback inside
 * Team Management -> Team Channels & Ops.
 */
export function DaltonFeedbackCard() {
  const { t } = useTranslation();
  const locale = useLocale();
  const [filter, setFilter] = useState<FeedbackFilter>('thumbs_down');
  const [expandedComments, setExpandedComments] = useState<Set<string>>(new Set());

  const feedbackQuery = useQuery({
    queryKey: queryKeys.dalton.feedback(filter),
    queryFn: () =>
      fetchDaltonFeedback(filter === 'thumbs_down' ? { rating: 'thumbs_down' } : undefined),
  });

  const categoryKeysQuery = useQuery({
    queryKey: ['dalton', 'feedback-category-keys'],
    staleTime: Infinity,
    queryFn: async () => {
      // withCopy: the categories module pulls the chat pack slots, whose copy
      // namespaces the Settings route does not load.
      const mod = await withCopy(
        () => import('@/pages/ChatAgent/components/thumbDownCategories'),
        ['plugins', 'toolArtifact', ...__PACK_COPY_CHAT__],
      )();
      return new Map(mod.ISSUE_CATEGORIES.map((c) => [c.value, c.key]));
    },
  });

  const items: DaltonFeedbackItem[] = feedbackQuery.data?.items ?? [];
  const categoryKeys = categoryKeysQuery.data;

  const toggleComment = (feedbackId: string) => {
    setExpandedComments((prev) => {
      const next = new Set(prev);
      if (next.has(feedbackId)) next.delete(feedbackId);
      else next.add(feedbackId);
      return next;
    });
  };

  const renderCategoryLabel = (value: string): string => {
    const key = categoryKeys?.get(value);
    return key ? t(`chatView:report.thumbs.categories.${key}`, { defaultValue: value }) : value;
  };

  return (
    <DaltonSettingsCard
      id="dalton-feedback"
      testId="dalton-feedback-card"
      title={t('dalton:feedback.title')}
      description={t('dalton:feedback.description')}
      layout="padded"
      bodyClassName="space-y-4"
      action={
        <div className="flex flex-wrap items-center gap-2 min-w-0">
          <SegmentedControl<FeedbackFilter>
            size="compact"
            label={t('dalton:feedback.filterAria')}
            value={filter}
            onChange={setFilter}
            optionClassName="h-9 md:h-auto"
            options={[
              {
                value: 'thumbs_down',
                label: t('dalton:feedback.filterThumbsDown'),
                testId: 'dalton-feedback-filter-down',
              },
              {
                value: 'all',
                label: t('dalton:feedback.filterAll'),
                testId: 'dalton-feedback-filter-all',
              },
            ]}
          />
          <DaltonRefreshButton
            busy={feedbackQuery.isFetching}
            onClick={() => void feedbackQuery.refetch()}
            testId="dalton-feedback-refresh"
          />
        </div>
      }
    >
      {feedbackQuery.isLoading ? (
        <DaltonLoadingRow label={t('dalton:common.loading')} />
      ) : feedbackQuery.isError ? (
        <DaltonInlineNotice tone="error" testId="dalton-feedback-error">
          {t('dalton:feedback.loadFailed')}
        </DaltonInlineNotice>
      ) : (
        <DaltonKeyValueList
          isEmpty={items.length === 0}
          empty={
            filter === 'thumbs_down'
              ? t('dalton:feedback.emptyThumbsDown')
              : t('dalton:feedback.empty')
          }
        >
          {items.map((item) => {
            const comment = item.comment?.trim() || '';
            const longComment = comment.length > 0 && isLongComment(comment);
            const commentOpen = expandedComments.has(item.feedback_id);
            const isDown = item.rating === 'thumbs_down';

            return (
              <DaltonItemRow
                key={item.feedback_id}
                testId={`dalton-feedback-row-${item.feedback_id}`}
                title={
                  <span className="flex flex-wrap items-center gap-2 min-w-0">
                    {item.thread_readable ? (
                      <Link
                        to={`/chat/t/${encodeURIComponent(item.thread_id)}`}
                        className="inline-flex min-w-0 items-center gap-1 [overflow-wrap:anywhere] hover:underline"
                        style={{ color: 'var(--color-text-primary)' }}
                        data-testid={`dalton-feedback-thread-link-${item.feedback_id}`}
                      >
                        <span className="min-w-0 [overflow-wrap:anywhere]">
                          {item.thread_title || t('dalton:feedback.untitledThread')}
                        </span>
                        <ArrowUpRight
                          className="h-3.5 w-3.5 shrink-0"
                          style={{ color: 'var(--color-text-tertiary)' }}
                        />
                      </Link>
                    ) : (
                      <span
                        className="min-w-0 [overflow-wrap:anywhere]"
                        style={{ color: 'var(--color-text-tertiary)' }}
                        data-testid={`dalton-feedback-thread-unreadable-${item.feedback_id}`}
                      >
                        {t('dalton:feedback.unreadableThread')}
                      </span>
                    )}
                    <DaltonStatusBadge
                      tone={isDown ? 'danger' : 'success'}
                      label={
                        <span className="inline-flex items-center gap-1">
                          {isDown ? (
                            <ThumbsDown className="h-3 w-3 shrink-0" />
                          ) : (
                            <ThumbsUp className="h-3 w-3 shrink-0" />
                          )}
                          <span>
                            {isDown
                              ? t('dalton:feedback.ratingDown')
                              : t('dalton:feedback.ratingUp')}
                          </span>
                        </span>
                      }
                    />
                    {item.consent_human_review && (
                      <DaltonStatusBadge
                        tone="warning"
                        label={t('dalton:feedback.humanReviewRequested')}
                        testId={`dalton-feedback-review-badge-${item.feedback_id}`}
                      />
                    )}
                  </span>
                }
                subtitle={
                  item.issue_categories.length > 0 || (comment && (!longComment || !commentOpen)) ? (
                    <span className="block space-y-1.5 min-w-0">
                      {item.issue_categories.length > 0 && (
                        <span className="flex flex-wrap items-center gap-1.5">
                          {item.issue_categories.map((cat) => (
                            <span
                              key={cat}
                              className="inline-flex max-w-full min-w-0 [overflow-wrap:anywhere]"
                            >
                              <TagBadge soft>
                                <span className="min-w-0 [overflow-wrap:anywhere]">{renderCategoryLabel(cat)}</span>
                              </TagBadge>
                            </span>
                          ))}
                        </span>
                      )}
                      {comment && !longComment && (
                        <span
                          className="block break-words whitespace-pre-wrap"
                          style={{ color: 'var(--color-text-secondary)' }}
                        >
                          {comment}
                        </span>
                      )}
                      {comment && longComment && !commentOpen && (
                        <span
                          className="block line-clamp-2 break-words"
                          style={{ color: 'var(--color-text-secondary)' }}
                        >
                          {comment}
                        </span>
                      )}
                    </span>
                  ) : undefined
                }
                meta={
                  <span className="flex flex-wrap items-center gap-x-3 gap-y-0.5 min-w-0">
                    {item.created_at && <span>{formatTimestamp(item.created_at, locale)}</span>}
                    <span className="min-w-0 [overflow-wrap:anywhere]">{item.member_display_name}</span>
                    {item.turn_index !== null && item.turn_index !== undefined && (
                      <span>{t('dalton:feedback.turn', { turn: item.turn_index })}</span>
                    )}
                  </span>
                }
                trailing={
                  longComment ? (
                    <Button
                      type="button"
                      variant="ghost"
                      size="sm"
                      className="tap-target h-9 md:h-7 gap-1 px-2 text-xs"
                      onClick={() => toggleComment(item.feedback_id)}
                      data-testid={`dalton-feedback-toggle-comment-${item.feedback_id}`}
                    >
                      {commentOpen ? (
                        <ChevronDown className="h-3.5 w-3.5" />
                      ) : (
                        <ChevronRight className="h-3.5 w-3.5" />
                      )}
                      <span>
                        {commentOpen
                          ? t('dalton:feedback.hideComment')
                          : t('dalton:feedback.showComment')}
                      </span>
                    </Button>
                  ) : undefined
                }
              >
                {longComment && (
                  <Disclosure open={commentOpen}>
                    <p
                      className="text-xs leading-5 break-words whitespace-pre-wrap"
                      style={{ color: 'var(--color-text-secondary)' }}
                      data-testid={`dalton-feedback-full-comment-${item.feedback_id}`}
                    >
                      {comment}
                    </p>
                  </Disclosure>
                )}
              </DaltonItemRow>
            );
          })}
        </DaltonKeyValueList>
      )}
    </DaltonSettingsCard>
  );
}
