/**
 * Lazy-loaded comment layer host for shared files (`/a/<code>` and `/shared/<code>`).
 *
 * Mounted only when `metadata.can_comment === true` and the entry file's viewer
 * supports comments, so anonymous and external visitors never load this chunk
 * or send comment requests.
 */
import React, { createContext, use, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, type ReactNode } from 'react';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { useTranslation } from 'react-i18next';
import { formatApiErrorDetail, retryUnlessClientError } from '@/api/errors';
import { LangAlphaMark } from '@/components/brand/LangAlphaMark';
import { toast } from '@/components/ui/use-toast';
import { useAuth } from '@/contexts/AuthContext';
import { useModelPickerOptions } from '@/hooks/useModelPickerOptions';
import { usePreferenceKey } from '@/hooks/usePreferenceKey';
import { resolveAntigravitySeriesSelection } from '@/lib/dalton/antigravityPicker';
import type { CommentCardCalls } from '@/lib/dalton/commentCardCalls';
import {
  FRESH_EYES_PREF_KEY,
  pickDefaultFreshEyesModel,
  readFreshEyesPreference,
} from '@/lib/dalton/freshEyesSelection';
import {
  addSharedFileCommentMessage,
  createRequestKeyTracker,
  createSharedFileComment,
  deleteSharedFileComment,
  editSharedFileCommentMessage,
  isAccessLostError,
  isSharedCommentWorking,
  listSharedFileComments,
  readBooleanPreference,
  removeSharedFileComment,
  SHARED_COMMENT_FOR_AGENT_PREF_KEY,
  sharedCommentsRefetchInterval,
  updateSharedFileCommentStatus,
  upsertSharedFileComment,
  type SharedFileComment,
  type SharedFileCommentListResponse,
} from '@/lib/dalton/sharedFileCommentsApi';
import { queryKeys } from '@/lib/queryKeys';
import { cn } from '@/lib/utils';
import type { ViewerCommentsTarget } from '@/pages/ChatAgent/components/viewers/comments/ViewerComments';
import { CommentComposer } from '@/pages/ChatAgent/components/viewers/html/comments/CommentComposer';
import {
  CommentStoreContext,
  type CommentCall,
  type CommentPlace,
  type CommentStore,
  type CommentTally,
  type CommentWriter,
  type StoreComposerProps,
  type StoredComments,
} from '@/pages/ChatAgent/components/viewers/html/comments/commentStore';
import { CommentSurfaceContext, type CommentSurface } from '@/pages/ChatAgent/components/viewers/html/comments/commentSurface';
import { CommentTools } from '@/pages/ChatAgent/components/viewers/html/comments/CommentTools';
import { LazyCommentLayer } from '@/pages/ChatAgent/components/viewers/html/comments/lazyCommentLayer';
import { useCommentUi } from '@/pages/ChatAgent/components/viewers/html/comments/useCommentUi';
import type { SharedPublicFileMetadata } from '@/pages/SharedChat/api';
import { isExcelPath } from './sharedFileCommentSupport';

const VIEW_ID = 'shared-file';

/** Matches the agent's message avatar in upstream `CommentCard`. */
function AgentAvatar() {
  return (
    <span
      aria-hidden
      className="grid h-[18px] w-[18px] shrink-0 place-items-center rounded-full border"
      style={{
        borderColor: 'var(--color-border-default)',
        backgroundColor: 'var(--color-bg-page)',
        color: 'var(--color-text-primary)',
      }}
    >
      <LangAlphaMark className="h-3 w-3 shrink-0 [stroke-width:4.5]" />
    </span>
  );
}

const WRITER: CommentWriter = {
  answerName: (t, message) => {
    const name = message.written_by_name?.trim();
    if (name) {
      return `${t('pageViewer:comments.agent')} · ${t('dalton:sharedComments.answering', { name })}`;
    }
    if (message.written_by) {
      return `${t('pageViewer:comments.agent')} · ${t('dalton:sharedComments.answering', { name: t('dalton:sharedComments.formerMember') })}`;
    }
    return t('pageViewer:comments.agent');
  },
  answerMark: () => <AgentAvatar />,
  personName: (t, message, me) => {
    if (message?.written_by && me && message.written_by === me) return t('sharedWorkspace.youShort');
    const name = message?.written_by_name?.trim();
    if (name) return name;
    return t('dalton:sharedComments.formerMember');
  },
};

interface SharedCommentRuntime {
  canAskBase: boolean;
  comments: SharedFileComment[] | undefined;
  loaded: boolean;
  fetching: boolean;
  failed: boolean;
  retry: () => void;
}

/** What the box submits: the layer hands it to `create` and `reply` as it is. */
interface SharedCommentCall extends CommentCall {
  /** Whether "For the agent" was offered; only then is the choice remembered. */
  canAsk: boolean;
  askAgent: boolean;
}

const askOf = (call: CommentCall): { canAsk: boolean; askAgent: boolean } => {
  const { canAsk = false, askAgent = false } = call as Partial<SharedCommentCall>;
  return { canAsk, askAgent };
};

const SharedCommentRuntimeContext = createContext<SharedCommentRuntime | null>(null);

function SharedCommentComposer({ value, onChange, placeholder, onSubmit, mode, replyTo }: StoreComposerProps) {
  const { t } = useTranslation();
  const runtime = use(SharedCommentRuntimeContext);
  const replyWorking = replyTo ? isSharedCommentWorking(replyTo) : false;
  const canAsk = Boolean(runtime?.canAskBase && !replyWorking);

  return (
    <CommentComposer
      value={value}
      onChange={onChange}
      placeholder={placeholder}
      mode={mode}
      canQueue={false}
      canSend={canAsk}
      noteOnly={!canAsk}
      noteLabel={t('pageViewer:comments.comment')}
      onSubmit={async (route) => {
        const call: SharedCommentCall = { text: value.trim(), bot: null, canAsk, askAgent: canAsk && route === 'send' };
        try {
          await onSubmit(call);
        } catch (err) {
          toast({ variant: 'destructive', description: formatApiErrorDetail(err, t) });
          throw err;
        }
      }}
    />
  );
}

function asSharedComment(comment: { comment_id: string }): SharedFileComment {
  return comment as SharedFileComment;
}

function sharedFileCommentsQueryOptions(artifactId: string, userId: string | null, enabled: boolean) {
  return {
    queryKey: queryKeys.dalton.sharedFileComments(artifactId, userId),
    queryFn: ({ signal }: { signal: AbortSignal }) => listSharedFileComments(artifactId, signal),
    enabled: enabled && Boolean(artifactId),
    retry: retryUnlessClientError,
    refetchIntervalInBackground: false,
    refetchInterval: (q: { state: { data?: SharedFileCommentListResponse; error: unknown } }) =>
      sharedCommentsRefetchInterval(q.state.data, q.state.error),
  };
}

export interface SharedFileCommentsShellProps {
  metadata: SharedPublicFileMetadata;
  isHtml: boolean;
  /** False when the viewer navigated away from the entry file (sub-page, sub-doc, raw source). */
  onEntry: boolean;
  onStale: () => void;
  children: (tools: ReactNode, comments: ViewerCommentsTarget | null) => ReactNode;
}

export default function SharedFileCommentsShell({
  metadata,
  isHtml,
  onEntry,
  onStale,
  children,
}: SharedFileCommentsShellProps): React.ReactElement {
  const { t } = useTranslation();
  const { userId } = useAuth();
  const queryClient = useQueryClient();
  const ui = useCommentUi();
  const { artifact_id: artifactId, path } = metadata;

  const forAgentPref = usePreferenceKey(SHARED_COMMENT_FOR_AGENT_PREF_KEY, readBooleanPreference);
  const savedModelPref = usePreferenceKey(FRESH_EYES_PREF_KEY, readFreshEyesPreference);

  const scopeKey = `${artifactId}:${userId ?? 'anon'}`;
  const [accessLostKey, setAccessLostKey] = useState<string | null>(null);
  const accessLost = accessLostKey === scopeKey;
  const accessLostKeyRef = useRef<string | null>(accessLostKey);
  useLayoutEffect(() => {
    accessLostKeyRef.current = accessLostKey;
  });
  const handledErrorRef = useRef<{ scopeKey: string; errorUpdatedAt: number } | null>(null);
  const requestKeysRef = useRef(createRequestKeyTracker());

  const queryKey = useMemo(
    () => queryKeys.dalton.sharedFileComments(artifactId, userId),
    [artifactId, userId],
  );
  const queryOptions = useMemo(
    () => sharedFileCommentsQueryOptions(artifactId, userId, !accessLost),
    [artifactId, userId, accessLost],
  );
  const commentsQuery = useQuery(queryOptions);

  const onStaleRef = useRef(onStale);
  useLayoutEffect(() => {
    onStaleRef.current = onStale;
  });

  const handleAccessLost = useCallback(() => {
    accessLostKeyRef.current = scopeKey;
    setAccessLostKey(scopeKey);
    void queryClient.cancelQueries({ queryKey });
    queryClient.removeQueries({ queryKey });
    onStaleRef.current();
  }, [queryClient, queryKey, scopeKey]);

  useEffect(() => {
    if (!commentsQuery.isError || !isAccessLostError(commentsQuery.error)) return;
    if (
      handledErrorRef.current?.scopeKey === scopeKey &&
      handledErrorRef.current.errorUpdatedAt === commentsQuery.errorUpdatedAt
    ) {
      return;
    }
    handledErrorRef.current = { scopeKey, errorUpdatedAt: commentsQuery.errorUpdatedAt };
    handleAccessLost();
  }, [commentsQuery.isError, commentsQuery.error, commentsQuery.errorUpdatedAt, handleAccessLost, scopeKey]);

  const claudeCodeAvailable = commentsQuery.data?.claude_code_available ?? false;
  const canAskAgent = commentsQuery.data?.can_ask_agent ?? false;

  const picker = useModelPickerOptions({
    surface: 'handoff',
    workspaceId: null,
    claudeCodeAllowed: claudeCodeAvailable,
  });

  const computedModel = useMemo(() => {
    if (!commentsQuery.data || picker.isLoading || !savedModelPref.isLoaded) return null;
    return pickDefaultFreshEyesModel({
      saved: savedModelPref.value,
      turnModelId: null,
      groups: picker.list.groups,
      metadata: picker.list.metadata,
      claudeCodeAvailable,
      rowStatus: picker.list.rowStatus,
    });
  }, [
    commentsQuery.data,
    picker.isLoading,
    picker.list.groups,
    picker.list.metadata,
    picker.list.rowStatus,
    savedModelPref.isLoaded,
    savedModelPref.value,
    claudeCodeAvailable,
  ]);

  const selectedModel = computedModel?.modelName ?? null;
  const seriesSelection = useMemo(
    () =>
      resolveAntigravitySeriesSelection(selectedModel, {
        seriesCatalog: picker.list.seriesCatalog,
        selectableSeries: picker.list.selectableSeries,
        rawMetadata: picker.list.rawMetadata,
        customModels: picker.list.customModels,
      }),
    [
      selectedModel,
      picker.list.seriesCatalog,
      picker.list.selectableSeries,
      picker.list.rawMetadata,
      picker.list.customModels,
    ],
  );
  const selectedEffort = seriesSelection ? null : (computedModel?.reasoningEffort ?? null);

  const canAskBase = Boolean(canAskAgent && selectedModel && !isExcelPath(path));

  const modelRef = useRef<{ modelName: string | null; reasoningEffort: string | null }>({
    modelName: selectedModel,
    reasoningEffort: selectedEffort,
  });
  useLayoutEffect(() => {
    modelRef.current = { modelName: selectedModel, reasoningEffort: selectedEffort };
  });

  const forAgentWriteRef = useRef(forAgentPref.write);
  useLayoutEffect(() => {
    forAgentWriteRef.current = forAgentPref.write;
  });

  const tRef = useRef(t);
  useLayoutEffect(() => {
    tRef.current = t;
  });

  // Keep the store object stable for the lifetime of (artifactId, userId, path)
  // so metadata refreshes, grant renewals, and preference updates never remount
  // the comment layer or discard an open draft.
  const store = useMemo<CommentStore>(() => {
    const storeScopeKey = `${artifactId}:${userId ?? 'anon'}`;
    const isLost = () => accessLostKeyRef.current === storeScopeKey;
    const updateCache = async (fn: (old: SharedFileCommentListResponse) => SharedFileCommentListResponse) => {
      const key = queryKeys.dalton.sharedFileComments(artifactId, userId);
      // Wait for any in-flight read to abort before writing so it cannot roll back this update.
      await queryClient.cancelQueries({ queryKey: key });
      // A refused read may not have reached the access-lost effect yet; writing would hide it.
      if (isLost() || isAccessLostError(queryClient.getQueryState(key)?.error)) return;
      const current = queryClient.getQueryData<SharedFileCommentListResponse>(key);
      if (!current) {
        // Initial read has not returned yet: refetch the whole list instead of seeding partial flags.
        void queryClient.invalidateQueries({ queryKey: key });
        return;
      }
      queryClient.setQueryData<SharedFileCommentListResponse>(key, fn(current));
    };
    // A refused write may be about one comment (deleted by a colleague, not theirs to resolve);
    // the list says whether the file itself can still be read.
    const rereadComments = () => {
      if (isLost()) return;
      void queryClient.invalidateQueries({ queryKey: queryKeys.dalton.sharedFileComments(artifactId, userId) });
    };

    const card: CommentCardCalls = {
      editMessageId: (c) => asSharedComment(c).can_edit_message_id ?? null,
      canResolve: (c) => Boolean(asSharedComment(c).can_resolve),
      canDelete: (c) => Boolean(asSharedComment(c).can_delete),
      edit: async (c, messageId, body) => {
        try {
          const updated = await editSharedFileCommentMessage(artifactId, c.comment_id, messageId, { body });
          await updateCache((old) => upsertSharedFileComment(old, updated));
        } catch (err) {
          if (isAccessLostError(err)) rereadComments();
          throw err;
        }
      },
      setStatus: async (c, status) => {
        try {
          const updated = await updateSharedFileCommentStatus(artifactId, c.comment_id, { status });
          await updateCache((old) => upsertSharedFileComment(old, updated));
        } catch (err) {
          if (isAccessLostError(err)) rereadComments();
          toast({ variant: 'destructive', description: formatApiErrorDetail(err, tRef.current) });
          throw err;
        }
      },
      remove: async (c) => {
        try {
          await deleteSharedFileComment(artifactId, c.comment_id);
          await updateCache((old) => removeSharedFileComment(old, c.comment_id));
        } catch (err) {
          if (isAccessLostError(err)) rereadComments();
          toast({ variant: 'destructive', description: formatApiErrorDetail(err, tRef.current) });
          throw err;
        }
      },
    };

    function useComments(): StoredComments {
      const runtime = use(SharedCommentRuntimeContext);
      return {
        comments: runtime?.comments,
        loaded: runtime?.loaded ?? false,
        fetching: runtime?.fetching ?? false,
        failed: runtime?.failed ?? false,
        retry: runtime?.retry ?? (() => {}),
      };
    }

    function useTally(): CommentTally {
      const runtime = use(SharedCommentRuntimeContext);
      return {
        comments: runtime?.comments,
        failed: runtime?.failed ?? false,
      };
    }

    function useSending() {
      return {
        calls: {
          Composer: SharedCommentComposer,
          card,
          working: isSharedCommentWorking,
          create: async (
            { path: targetPath, anchor }: { path: string; anchor: Parameters<typeof createSharedFileComment>[1]['anchor'] },
            call: CommentCall,
          ) => {
            const { canAsk, askAgent } = askOf(call);
            const model = modelRef.current;
            const payload = {
              anchor,
              body: call.text.trim(),
              ask_agent: askAgent,
              ...(askAgent && model.modelName
                ? { model_name: model.modelName, reasoning_effort: model.reasoningEffort }
                : {}),
            };
            const slot = 'create';
            const requestKey = requestKeysRef.current.keyFor(slot, JSON.stringify({ slot, path: targetPath, ...payload }));
            try {
              const saved = await createSharedFileComment(artifactId, { ...payload, request_key: requestKey });
              requestKeysRef.current.clear(slot, requestKey);
              await updateCache((old) => upsertSharedFileComment(old, saved));
              if (canAsk) void forAgentWriteRef.current(() => ({ next: askAgent }));
              return saved;
            } catch (err) {
              if (isAccessLostError(err)) rereadComments();
              throw err;
            }
          },
          reply: async (comment: { comment_id: string }, call: CommentCall) => {
            const { canAsk, askAgent } = askOf(call);
            const model = modelRef.current;
            const payload = {
              body: call.text.trim(),
              ask_agent: askAgent,
              ...(askAgent && model.modelName
                ? { model_name: model.modelName, reasoning_effort: model.reasoningEffort }
                : {}),
            };
            const slot = `reply:${comment.comment_id}`;
            const requestKey = requestKeysRef.current.keyFor(slot, JSON.stringify({ slot, ...payload }));
            try {
              const saved = await addSharedFileCommentMessage(artifactId, comment.comment_id, { ...payload, request_key: requestKey });
              requestKeysRef.current.clear(slot, requestKey);
              await updateCache((old) => upsertSharedFileComment(old, saved));
              if (canAsk) void forAgentWriteRef.current(() => ({ next: askAgent }));
              return saved;
            } catch (err) {
              if (isAccessLostError(err)) rereadComments();
              throw err;
            }
          },
        },
      };
    }

    function useReplyDraft() {
      return useState('');
    }

    return {
      key: `shared-file:${artifactId}:${userId ?? 'anon'}`,
      // Separate from owner workspace drafts on the same path.
      drafts: `shared-file:${artifactId}`,
      pictures: false,
      writer: WRITER,
      useComments,
      useTally,
      useSending,
      useReplyDraft,
    };
  }, [artifactId, userId, queryClient]);

  // Always pass a boolean: false until loaded or when never chosen.
  const defaultForAgent = forAgentPref.isLoaded ? forAgentPref.value : false;
  const surface = useMemo<CommentSurface>(() => ({ defaultForAgent }), [defaultForAgent]);

  const { data: queryData, isSuccess, isError, isFetching, refetch } = commentsQuery;
  const retryComments = useCallback(() => {
    void refetch();
  }, [refetch]);

  const runtime = useMemo<SharedCommentRuntime>(() => ({
    canAskBase,
    comments: queryData?.comments,
    loaded: isSuccess || isError,
    fetching: isFetching,
    failed: isError && !queryData,
    retry: retryComments,
  }), [canAskBase, queryData, isSuccess, isError, isFetching, retryComments]);

  // Use `post` so no owner workspace artifact record is ever queried and a
  // framed HTML script cannot spoof `bridge.path`.
  const place = useMemo<CommentPlace>(() => ({ kind: 'post', path }), [path]);
  const target = useMemo<ViewerCommentsTarget>(
    () => ({ workspaceId: artifactId, kind: 'post', path, tabId: VIEW_ID, ui, active: onEntry }),
    [artifactId, path, ui, onEntry],
  );

  const { setMode, setList } = ui;
  useEffect(() => {
    if (!onEntry) {
      setMode(VIEW_ID, false);
      setList(VIEW_ID, false);
    }
  }, [onEntry, setMode, setList]);

  useEffect(() => {
    if (onEntry) void LazyCommentLayer.preload();
  }, [onEntry]);

  const tools = (
    <span
      className={cn('inline-flex items-center', !onEntry && 'opacity-50')}
      inert={!onEntry || undefined}
      data-testid="shared-comment-tools"
      data-disabled={!onEntry || undefined}
    >
      <CommentTools
        tabId={VIEW_ID}
        workspaceId={artifactId}
        target={place}
        ui={ui}
        variant="bar"
        modeTitle={isHtml ? t('pageViewer:comments.modeTitle') : t('pageViewer:comments.modeTitleFile')}
      />
    </span>
  );

  return (
    <SharedCommentRuntimeContext value={runtime}>
      <CommentStoreContext value={store}>
        <CommentSurfaceContext value={surface}>
          {children(accessLost ? null : tools, !accessLost && onEntry ? target : null)}
        </CommentSurfaceContext>
      </CommentStoreContext>
    </SharedCommentRuntimeContext>
  );
}
