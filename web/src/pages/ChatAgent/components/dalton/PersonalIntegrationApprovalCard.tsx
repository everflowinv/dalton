import React, { useMemo, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Calendar, Check, ShieldAlert, X } from 'lucide-react';
import type { TFunction } from 'i18next';
import { CheckboxChoice } from '@/components/ui/choice';
import type { ElicitationResponseEntry } from '@/types/api';
import type { ToolApprovalState } from '@/types/chat';
import type { ToolApprovalDecisionExtra } from '../../session/interrupts/answerBoard';
import { SettledStep } from '../SettledStep';
import { ResolveSwap } from '../decisionCardMotion';

interface PersonalIntegrationApprovalCardProps {
  data: ToolApprovalState;
  onApprove?: (extra?: ToolApprovalDecisionExtra) => void;
  onReject?: (message?: string, extra?: ToolApprovalDecisionExtra) => void;
  resultLost?: boolean;
  toolResultContent?: unknown;
}

function parseUnconfirmedWriteNotice(
  toolResultContent: unknown,
  resultLost: boolean | undefined,
  t: TFunction,
  isChinese: boolean,
): string | null {
  if (toolResultContent !== undefined && toolResultContent !== null) {
    let parsed: Record<string, unknown> | null = null;
    if (typeof toolResultContent === 'string') {
      try {
        const obj = JSON.parse(toolResultContent);
        if (obj && typeof obj === 'object' && !Array.isArray(obj)) {
          parsed = obj as Record<string, unknown>;
        }
      } catch {
        parsed = null;
      }
    } else if (typeof toolResultContent === 'object' && !Array.isArray(toolResultContent)) {
      parsed = toolResultContent as Record<string, unknown>;
    }
    if (parsed && parsed.error === 'write_result_unconfirmed') {
      if (isChinese && typeof parsed.message === 'string' && parsed.message.trim()) {
        return parsed.message.trim();
      }
      if (parsed.status === 'event_created_attendees_unconfirmed') {
        const eventId = typeof parsed.event_id === 'string' ? parsed.event_id.trim() : '';
        return eventId
          ? t('dalton:personalIntegrationApproval.unconfirmedAttendeesWithId', { eventId })
          : t('dalton:personalIntegrationApproval.unconfirmedAttendees');
      }
      return t('dalton:personalIntegrationApproval.unconfirmedWriteResult');
    }
  }
  if (resultLost) {
    return t('dalton:personalIntegrationApproval.unconfirmedWriteLost');
  }
  return null;
}

function extractAttendeeEmails(raw: unknown): string[] {
  if (!Array.isArray(raw)) return [];
  const out: string[] = [];
  const seen = new Set<string>();
  for (const item of raw) {
    let email = '';
    if (typeof item === 'string') {
      email = item.trim();
    } else if (item && typeof item === 'object') {
      const rec = item as Record<string, unknown>;
      if (rec.self === true) continue;
      email =
        typeof rec.email === 'string'
          ? rec.email.trim()
          : typeof rec.third_party_email === 'string'
            ? rec.third_party_email.trim()
            : '';
    }
    if (!email) continue;
    const low = email.toLowerCase();
    if (!seen.has(low)) {
      seen.add(low);
      out.push(email);
    }
  }
  return out;
}

interface ElicitationSchemaProperty {
  title?: string;
  type?: string;
  enum?: unknown[];
  enumNames?: string[];
  description?: string;
}

interface ParsedElicitationItem {
  key: string;
  message: string;
  properties: Record<string, ElicitationSchemaProperty>;
  required: string[];
}

function parseInputRequests(
  raw: Record<string, unknown> | undefined,
): ParsedElicitationItem[] {
  if (!raw || typeof raw !== 'object') return [];
  const items: ParsedElicitationItem[] = [];
  for (const [key, def] of Object.entries(raw)) {
    const defObj = def && typeof def === 'object' ? (def as Record<string, unknown>) : {};
    const params =
      defObj.params && typeof defObj.params === 'object'
        ? (defObj.params as Record<string, unknown>)
        : {};
    const schema =
      params.requestedSchema && typeof params.requestedSchema === 'object'
        ? (params.requestedSchema as Record<string, unknown>)
        : {};
    const properties =
      schema.properties && typeof schema.properties === 'object'
        ? (schema.properties as Record<string, ElicitationSchemaProperty>)
        : {};
    const required = Array.isArray(schema.required)
      ? schema.required.filter((r): r is string => typeof r === 'string')
      : [];
    items.push({
      key,
      message: typeof params.message === 'string' ? params.message : '',
      properties,
      required,
    });
  }
  return items;
}

function extractEventBound(
  eventObj: Record<string, unknown> | null,
  field: 'start' | 'end',
): string | null {
  if (!eventObj) return null;
  const bound = eventObj[field];
  if (!bound || typeof bound !== 'object') return null;
  const rec = bound as Record<string, unknown>;
  if (typeof rec.dateTime === 'string' && rec.dateTime) return rec.dateTime;
  if (typeof rec.date === 'string' && rec.date) return rec.date;
  return null;
}

function getActionTitle(actionType: string, t: TFunction): string {
  switch (actionType) {
    case 'dalton_calendar_create_event':
      return t('dalton:personalIntegrationApproval.titles.createEvent');
    case 'dalton_calendar_update_event':
      return t('dalton:personalIntegrationApproval.titles.updateEvent');
    case 'dalton_calendar_delete_event':
      return t('dalton:personalIntegrationApproval.titles.deleteEvent');
    case 'dalton_google_mcp_elicitation':
      return t('dalton:personalIntegrationApproval.titles.elicitation');
    case 'dalton_mail_create_draft':
      return t('dalton:personalIntegrationApproval.titles.mailCreateDraft');
    case 'dalton_mail_send':
      return t('dalton:personalIntegrationApproval.titles.mailSend');
    default:
      return t('dalton:personalIntegrationApproval.titles.default');
  }
}

export function PersonalIntegrationApprovalCard({
  data,
  onApprove,
  onReject,
  resultLost,
  toolResultContent,
}: PersonalIntegrationApprovalCardProps): React.ReactElement {
  const { t, i18n } = useTranslation();
  const isChinese = (i18n.resolvedLanguage ?? i18n.language ?? '').toLowerCase().startsWith('zh');
  const actionType = data.actionType || data.toolName;
  const isElicitation = actionType === 'dalton_google_mcp_elicitation';
  const isCalendarAction = actionType.startsWith('dalton_calendar_') || isElicitation;
  const requiresSecondConfirm = Boolean(data.requiresSecondConfirm);
  const canAct = !!onApprove || !!onReject;
  const isApproved = data.status === 'approved';
  const isRejected = data.status === 'rejected';

  const [secondConfirmed, setSecondConfirmed] = useState(false);
  const [reason, setReason] = useState('');

  const elicitationItems = useMemo(
    () => (isElicitation ? parseInputRequests(data.inputRequests) : []),
    [isElicitation, data.inputRequests],
  );

  // Per-<request_key> form values keyed as `${reqKey}.${propName}`
  const [formValues, setFormValues] = useState<Record<string, unknown>>({});

  const args = data.args || {};
  const providerLabel =
    isCalendarAction && args.provider === 'feishu'
      ? t('dalton:personalIntegrationApproval.provider.feishu')
      : isCalendarAction && args.provider === 'google'
        ? t('dalton:personalIntegrationApproval.provider.google')
        : typeof args.provider_label === 'string'
          ? args.provider_label
          : args.provider === 'feishu'
            ? t('dalton:personalIntegrationApproval.provider.feishu')
            : t('dalton:personalIntegrationApproval.provider.google');
  const externalAttendees = Array.isArray(args.external_attendees)
    ? args.external_attendees.filter((a): a is string => typeof a === 'string')
    : [];
  const beforeEvent =
    args.before && typeof args.before === 'object'
      ? (args.before as Record<string, unknown>)
      : null;
  const beforeStart = extractEventBound(beforeEvent, 'start');
  const beforeEnd = extractEventBound(beforeEvent, 'end');
  const displayStart =
    typeof args.start_time === 'string' && args.start_time
      ? args.start_time
      : actionType === 'dalton_calendar_delete_event'
        ? beforeStart
        : null;
  const displayEnd =
    typeof args.end_time === 'string' && args.end_time
      ? args.end_time
      : actionType === 'dalton_calendar_delete_event'
        ? beforeEnd
        : null;
  const normalizedPayload =
    args.normalized_payload && typeof args.normalized_payload === 'object'
      ? (args.normalized_payload as Record<string, unknown>)
      : null;
  const hasDescriptionChange =
    typeof args.description === 'string' ||
    args.description_set === true ||
    Boolean(normalizedPayload && 'description' in normalizedPayload);
  const descriptionValue =
    typeof args.description === 'string'
      ? args.description
      : typeof normalizedPayload?.description === 'string'
        ? normalizedPayload.description
        : '';
  const hasLocationChange =
    typeof args.location === 'string' ||
    args.location_set === true ||
    Boolean(normalizedPayload && 'location' in normalizedPayload);
  const locationValue =
    typeof args.location === 'string'
      ? args.location
      : typeof normalizedPayload?.location === 'string'
        ? normalizedPayload.location
        : '';
  const remindersArray = Array.isArray(args.reminders)
    ? args.reminders
    : Array.isArray(normalizedPayload?.overrideReminders)
      ? (normalizedPayload.overrideReminders as unknown[])
      : Array.isArray(normalizedPayload?.reminders)
        ? (normalizedPayload.reminders as unknown[])
        : null;
  const useDefaultReminders =
    typeof args.use_default_reminders === 'boolean'
      ? args.use_default_reminders
      : typeof normalizedPayload?.useDefaultReminders === 'boolean'
        ? normalizedPayload.useDefaultReminders
        : null;
  const listSeparator = t('dalton:personalIntegrationApproval.listSeparator');
  const reminderLabel = useMemo(() => {
    if (remindersArray !== null) {
      if (remindersArray.length === 0) {
        return t('dalton:personalIntegrationApproval.reminderRemoveAll');
      }
      return remindersArray
        .map((r) => {
          const obj = r && typeof r === 'object' ? (r as Record<string, unknown>) : {};
          const minutes = String(obj.minutes ?? 10);
          return obj.method === 'email'
            ? t('dalton:personalIntegrationApproval.reminderEmailMinutesBefore', { minutes })
            : t('dalton:personalIntegrationApproval.reminderMinutesBefore', { minutes });
        })
        .join(listSeparator);
    }
    if (useDefaultReminders === true) {
      return t('dalton:personalIntegrationApproval.reminderDefaultOn');
    }
    if (useDefaultReminders === false) {
      return t('dalton:personalIntegrationApproval.reminderDefaultOff');
    }
    return null;
  }, [remindersArray, useDefaultReminders, listSeparator, t]);

  const unconfirmedWriteNotice = useMemo(
    () =>
      isApproved && !isElicitation
        ? parseUnconfirmedWriteNotice(toolResultContent, resultLost, t, isChinese)
        : null,
    [isApproved, isElicitation, toolResultContent, resultLost, t, isChinese],
  );

  const hasAttendeesChange =
    args.attendees_set === true ||
    Array.isArray(args.attendees) ||
    Boolean(normalizedPayload && 'attendees' in normalizedPayload);
  const targetAttendees = useMemo(() => {
    if (Array.isArray(args.attendees)) return extractAttendeeEmails(args.attendees);
    if (Array.isArray(normalizedPayload?.attendees)) {
      return extractAttendeeEmails(normalizedPayload.attendees);
    }
    return [];
  }, [args.attendees, normalizedPayload]);
  const beforeAttendees = useMemo(() => {
    if (Array.isArray(args.before_attendees)) return extractAttendeeEmails(args.before_attendees);
    return extractAttendeeEmails(beforeEvent?.attendees);
  }, [args.before_attendees, beforeEvent]);
  const addedAttendees = useMemo(() => {
    if (Array.isArray(args.attendees_added)) return extractAttendeeEmails(args.attendees_added);
    if (!hasAttendeesChange) return [];
    if (actionType === 'dalton_calendar_create_event') return targetAttendees;
    const beforeLow = new Set(beforeAttendees.map((e) => e.toLowerCase()));
    return targetAttendees.filter((e) => !beforeLow.has(e.toLowerCase()));
  }, [args.attendees_added, hasAttendeesChange, actionType, targetAttendees, beforeAttendees]);
  const removedAttendees = useMemo(() => {
    if (Array.isArray(args.attendees_removed)) return extractAttendeeEmails(args.attendees_removed);
    if (!hasAttendeesChange || actionType !== 'dalton_calendar_update_event') return [];
    const targetLow = new Set(targetAttendees.map((e) => e.toLowerCase()));
    return beforeAttendees.filter((e) => !targetLow.has(e.toLowerCase()));
  }, [args.attendees_removed, hasAttendeesChange, actionType, targetAttendees, beforeAttendees]);
  // Only when the request actually removes attendees and leaves none.
  const attendeesCleared =
    hasAttendeesChange &&
    actionType === 'dalton_calendar_update_event' &&
    removedAttendees.length > 0 &&
    (typeof args.attendees_cleared === 'boolean'
      ? args.attendees_cleared
      : targetAttendees.length === 0);

  const title = getActionTitle(actionType, t);
  const recurrenceRules = Array.isArray(args.recurrence)
    ? args.recurrence.filter((r): r is string => typeof r === 'string' && r.length > 0)
    : [];
  const isDelete = actionType === 'dalton_calendar_delete_event';
  const recurrenceScopeLabel =
    args.recurrence_scope === 'series'
      ? isDelete
        ? t('dalton:personalIntegrationApproval.recurrenceScope.seriesDelete')
        : t('dalton:personalIntegrationApproval.recurrenceScope.seriesUpdate')
      : args.recurrence_scope === 'instance'
        ? isDelete
          ? t('dalton:personalIntegrationApproval.recurrenceScope.instanceDelete')
          : t('dalton:personalIntegrationApproval.recurrenceScope.instanceUpdate')
        : null;

  const handleApproveStandard = () => {
    if (!onApprove) return;
    if (requiresSecondConfirm) {
      if (!secondConfirmed || !data.payloadSha256) return;
      onApprove({
        secondConfirmAcknowledged: true,
        confirmedPayloadSha256: data.payloadSha256,
      });
      return;
    }
    onApprove();
  };

  const handleElicitationAccept = (overrideKey?: string, overrideProp?: string, overrideVal?: unknown) => {
    if (!onApprove) return;
    const responses: Record<string, ElicitationResponseEntry> = {};
    for (const item of elicitationItems) {
      const content: Record<string, unknown> = {};
      for (const propName of Object.keys(item.properties)) {
        if (overrideKey === item.key && overrideProp === propName) {
          content[propName] = overrideVal;
        } else {
          const val = formValues[`${item.key}.${propName}`];
          if (val !== undefined) {
            content[propName] = val;
          }
        }
      }
      responses[item.key] = { action: 'accept', content };
    }
    onApprove({ elicitationResponses: responses });
  };

  const handleElicitationDecline = (action: 'decline' | 'cancel') => {
    if (!onReject) return;
    const responses: Record<string, ElicitationResponseEntry> = {};
    for (const item of elicitationItems) {
      responses[item.key] = { action };
    }
    onReject(reason.trim() || undefined, { elicitationResponses: responses });
  };

  const detailContent = isElicitation ? (
    <div className="space-y-3">
      {elicitationItems.map((item) => (
        <div
          key={item.key}
          data-testid={`elicitation-request-${item.key}`}
          className="rounded-lg px-3.5 py-2.5 space-y-2 text-xs"
          style={{ border: '1px solid var(--color-border-muted)' }}
        >
          {item.message && (
            <div className="whitespace-pre-wrap text-(--color-text-primary)">{item.message}</div>
          )}
          {Object.entries(item.properties).map(([propName, prop]) => {
            const fieldId = `${item.key}.${propName}`;
            if (Array.isArray(prop.enum) && prop.enum.length > 0) {
              return (
                <div key={propName} className="space-y-1.5">
                  {prop.title && (
                    <div className="font-medium text-(--color-text-secondary)">{prop.title}</div>
                  )}
                  <div className="flex flex-wrap gap-2">
                    {prop.enum.map((optVal, idx) => {
                      const optLabel =
                        Array.isArray(prop.enumNames) && typeof prop.enumNames[idx] === 'string'
                          ? prop.enumNames[idx]
                          : String(optVal);
                      const isSelected = formValues[fieldId] === optVal;
                      return (
                        <button
                          key={String(optVal)}
                          type="button"
                          disabled={!canAct}
                          onClick={() => {
                            if (
                              elicitationItems.length === 1 &&
                              Object.keys(item.properties).length === 1
                            ) {
                              handleElicitationAccept(item.key, propName, optVal);
                            } else {
                              setFormValues((prev) => ({ ...prev, [fieldId]: optVal }));
                            }
                          }}
                          className="press text-xs px-3 py-1.5 rounded-md font-medium border"
                          style={{
                            borderColor: isSelected
                              ? 'var(--color-btn-primary-bg)'
                              : 'var(--color-border-muted)',
                            backgroundColor: isSelected
                              ? 'var(--color-btn-primary-bg)'
                              : 'transparent',
                            color: isSelected
                              ? 'var(--color-btn-primary-text)'
                              : 'var(--color-text-primary)',
                          }}
                        >
                          {optLabel}
                        </button>
                      );
                    })}
                  </div>
                </div>
              );
            }
            return (
              <label key={propName} className="block space-y-1">
                <span className="font-medium text-(--color-text-secondary)">
                  {prop.title || propName}
                </span>
                <input
                  type="text"
                  disabled={!canAct}
                  value={String(formValues[fieldId] ?? '')}
                  onChange={(e) =>
                    setFormValues((prev) => ({ ...prev, [fieldId]: e.target.value }))
                  }
                  className="w-full text-xs px-2.5 py-1.5 rounded-md bg-transparent outline-hidden"
                  style={{
                    border: '1px solid var(--color-border-muted)',
                    color: 'var(--color-text-primary)',
                  }}
                />
              </label>
            );
          })}
        </div>
      ))}
    </div>
  ) : (
    <div
      className="rounded-lg px-4 py-3 space-y-1.5 text-xs"
      style={{ border: '1px solid var(--color-border-muted)' }}
    >
      <div className="flex flex-wrap gap-x-4 gap-y-1 text-(--color-text-secondary)">
        <span>{t('dalton:personalIntegrationApproval.fieldPlatform', { provider: providerLabel })}</span>
        {typeof args.calendar_id === 'string' && (
          <span>
            {t('dalton:personalIntegrationApproval.fieldCalendar', {
              calendar:
                args.calendar_id === 'primary'
                  ? t('dalton:personalIntegrationApproval.primaryCalendar')
                  : args.calendar_id,
            })}
          </span>
        )}
        {typeof args.account_email === 'string' && args.account_email && (
          <span>{t('dalton:personalIntegrationApproval.fieldAccount', { email: args.account_email })}</span>
        )}
      </div>
      {typeof args.summary === 'string' && args.summary && (
        <div className="text-sm font-medium text-(--color-text-primary)">{args.summary}</div>
      )}
      {(displayStart || displayEnd) && (
        <div
          data-testid="calendar-approval-time"
          className="text-(--color-text-secondary)"
        >
          {actionType === 'dalton_calendar_delete_event'
            ? t('dalton:personalIntegrationApproval.fieldOriginalTime')
            : t('dalton:personalIntegrationApproval.fieldTime')}
          {String(displayStart || '')} → {String(displayEnd || '')}
          {typeof args.timezone === 'string' ? ` (${args.timezone})` : ''}
        </div>
      )}
      {recurrenceScopeLabel && (
        <div
          data-testid="calendar-approval-recurrence"
          className="rounded-md p-2 bg-(--color-warning-soft) text-(--color-text-primary) space-y-0.5"
        >
          <div className="font-medium">{recurrenceScopeLabel}</div>
          {recurrenceRules.length > 0 && (
            <div>
              {t('dalton:personalIntegrationApproval.fieldRecurrenceRules', {
                rules: recurrenceRules.join(t('dalton:personalIntegrationApproval.semicolonSeparator')),
              })}
            </div>
          )}
        </div>
      )}
      {hasLocationChange && !(isDelete && !locationValue) && (
        <div
          data-testid="calendar-approval-location"
          className="text-(--color-text-secondary)"
        >
          {t('dalton:personalIntegrationApproval.fieldLocation', {
            location:
              locationValue.length > 0
                ? locationValue
                : t('dalton:personalIntegrationApproval.clearLocation'),
          })}
        </div>
      )}
      {hasDescriptionChange && !(isDelete && !descriptionValue) && (
        <div
          data-testid="calendar-approval-description"
          className="text-(--color-text-secondary) whitespace-pre-wrap"
        >
          {t('dalton:personalIntegrationApproval.fieldDescription', {
            description:
              descriptionValue.length > 0
                ? descriptionValue
                : t('dalton:personalIntegrationApproval.clearDescription'),
          })}
        </div>
      )}
      {reminderLabel && (
        <div
          data-testid="calendar-approval-reminders"
          className="text-(--color-text-secondary)"
        >
          {t('dalton:personalIntegrationApproval.fieldReminders', { reminder: reminderLabel })}
        </div>
      )}
      {hasAttendeesChange &&
        (actionType === 'dalton_calendar_update_event' || targetAttendees.length > 0) && (
          <div
            data-testid="calendar-approval-attendees"
            className="text-(--color-text-secondary) space-y-0.5"
          >
            {attendeesCleared ? (
              <div>
                {removedAttendees.length > 0
                  ? t('dalton:personalIntegrationApproval.attendeesClearedWithRemoved', {
                      list: removedAttendees.join(listSeparator),
                    })
                  : t('dalton:personalIntegrationApproval.attendeesCleared')}
              </div>
            ) : actionType === 'dalton_calendar_create_event' ? (
              <div>
                {t('dalton:personalIntegrationApproval.fieldAttendees', {
                  list: targetAttendees.join(listSeparator),
                })}
              </div>
            ) : (
              <>
                {addedAttendees.length > 0 && (
                  <div>
                    {t('dalton:personalIntegrationApproval.fieldAttendeesAdded', {
                      list: addedAttendees.join(listSeparator),
                    })}
                  </div>
                )}
                {removedAttendees.length > 0 && (
                  <div>
                    {t('dalton:personalIntegrationApproval.fieldAttendeesRemoved', {
                      list: removedAttendees.join(listSeparator),
                    })}
                  </div>
                )}
                <div>
                  {t('dalton:personalIntegrationApproval.fieldAttendeesAfter', {
                    list: targetAttendees.join(listSeparator),
                  })}
                </div>
              </>
            )}
          </div>
        )}
      {beforeEvent && (
        <div className="pt-1 border-t border-(--color-border-muted) text-(--color-text-tertiary) space-y-0.5">
          {typeof beforeEvent.summary === 'string' && (
            <div>
              {t('dalton:personalIntegrationApproval.fieldBeforeSummary', {
                summary: beforeEvent.summary,
              })}
            </div>
          )}
          {(beforeStart || beforeEnd) && actionType !== 'dalton_calendar_delete_event' && (
            <div data-testid="calendar-approval-before-time">
              {t('dalton:personalIntegrationApproval.fieldBeforeTime')}
              {String(beforeStart || '')} → {String(beforeEnd || '')}
            </div>
          )}
          {typeof beforeEvent.location === 'string' &&
            beforeEvent.location &&
            actionType !== 'dalton_calendar_delete_event' && (
              <div>
                {t('dalton:personalIntegrationApproval.fieldBeforeLocation', {
                  location: beforeEvent.location,
                })}
              </div>
            )}
          {typeof beforeEvent.description === 'string' && beforeEvent.description && (
            <div className="whitespace-pre-wrap">
              {t('dalton:personalIntegrationApproval.fieldBeforeDescription', {
                description: beforeEvent.description,
              })}
            </div>
          )}
          {actionType === 'dalton_calendar_delete_event' && beforeAttendees.length > 0 && (
            <div data-testid="calendar-approval-delete-attendees">
              {t('dalton:personalIntegrationApproval.fieldAttendees', {
                list: beforeAttendees.join(listSeparator),
              })}
            </div>
          )}
        </div>
      )}
      {externalAttendees.length > 0 && (
        <div
          data-testid="l2-attendees-warning"
          className="mt-2 rounded-md p-2.5 space-y-1 bg-(--color-warning-soft) text-(--color-text-primary)"
        >
          <div className="flex items-center gap-1.5 font-medium">
            <ShieldAlert className="h-3.5 w-3.5 shrink-0" />
            {t('dalton:personalIntegrationApproval.l2WarningTitle')}
          </div>
          <div className="text-(--color-text-secondary)">{externalAttendees.join(listSeparator)}</div>
        </div>
      )}
    </div>
  );

  const showSubmitElicitationBtn =
    isElicitation &&
    (elicitationItems.length > 1 ||
      elicitationItems.some((item) =>
        Object.values(item.properties).some((p) => !Array.isArray(p.enum) || p.enum.length === 0),
      ));

  return (
    <ResolveSwap
      resolved={isApproved || isRejected}
      settled={
        <div className="space-y-2">
          <SettledStep
            verdict={isApproved ? 'approved' : 'rejected'}
            reason={isRejected ? data.reason : null}
            label={
              unconfirmedWriteNotice
                ? t('dalton:personalIntegrationApproval.statusUnconfirmed', { title })
                : isApproved
                  ? t('dalton:personalIntegrationApproval.statusApproved', { title })
                  : t('dalton:personalIntegrationApproval.statusRejected', { title })
            }
          >
            {detailContent}
          </SettledStep>
          {unconfirmedWriteNotice && (
            <div
              data-testid="calendar-write-unconfirmed-notice"
              className="rounded-md p-2.5 text-xs bg-(--color-warning-soft) text-(--color-text-primary) flex items-start gap-1.5"
            >
              <ShieldAlert className="h-3.5 w-3.5 shrink-0 mt-0.5" />
              <span>{unconfirmedWriteNotice}</span>
            </div>
          )}
        </div>
      }
    >
      <div data-testid="personal-integration-approval-card" className="space-y-3">
        <div className="flex items-center gap-2.5">
          <Calendar className="h-4 w-4 shrink-0 text-(--color-text-secondary)" />
          <div className="min-w-0 flex-1">
            <div className="text-[0.9375rem] font-medium text-(--color-text-primary)">
              {title}
            </div>
            <div className="text-xs text-(--color-text-tertiary)">
              {providerLabel}
              {data.riskLevel ? ` · ${data.riskLevel}` : ''}
            </div>
          </div>
        </div>

        {detailContent}

        {canAct && !isElicitation && requiresSecondConfirm && (
          <CheckboxChoice
            checked={secondConfirmed}
            onCheckedChange={setSecondConfirmed}
            className="items-center gap-2 text-xs text-(--color-text-primary)"
          >
            <span>{t('dalton:personalIntegrationApproval.secondConfirmLabel')}</span>
          </CheckboxChoice>
        )}

        {canAct && !isElicitation && (
          <div className="flex flex-wrap items-center gap-2">
            <button
              type="button"
              onClick={handleApproveStandard}
              disabled={!onApprove || (requiresSecondConfirm && !secondConfirmed)}
              className="press flex items-center gap-1.5 text-sm px-4 py-2 rounded-md font-medium disabled:opacity-50"
              style={{
                backgroundColor: 'var(--color-btn-primary-bg)',
                color: 'var(--color-btn-primary-text)',
              }}
            >
              <Check className="h-3.5 w-3.5 stroke-[2.5]" />
              {t('dalton:personalIntegrationApproval.approveButton')}
            </button>
            <button
              type="button"
              onClick={() => onReject?.(reason.trim() || undefined)}
              disabled={!onReject}
              className="press flex items-center gap-1.5 text-sm px-4 py-2 rounded-md font-medium disabled:opacity-50"
              style={{
                backgroundColor: 'var(--color-border-muted)',
                color: 'var(--color-text-tertiary)',
              }}
            >
              <X className="h-3.5 w-3.5" />
              {t('dalton:personalIntegrationApproval.cancelButton')}
            </button>
            <input
              type="text"
              value={reason}
              onChange={(e) => setReason(e.target.value)}
              maxLength={200}
              placeholder={t('dalton:personalIntegrationApproval.reasonPlaceholder')}
              aria-label={t('dalton:personalIntegrationApproval.reasonAriaLabel')}
              className="flex-1 min-w-40 text-sm px-3 py-2 rounded-md bg-transparent outline-hidden"
              style={{
                border: '1px solid var(--color-border-muted)',
                color: 'var(--color-text-primary)',
              }}
            />
          </div>
        )}

        {canAct && isElicitation && (
          <div className="flex flex-wrap items-center gap-2">
            {showSubmitElicitationBtn && (
              <button
                type="button"
                onClick={() => handleElicitationAccept()}
                disabled={!onApprove}
                className="press flex items-center gap-1.5 text-sm px-4 py-2 rounded-md font-medium disabled:opacity-50"
                style={{
                  backgroundColor: 'var(--color-btn-primary-bg)',
                  color: 'var(--color-btn-primary-text)',
                }}
              >
                <Check className="h-3.5 w-3.5 stroke-[2.5]" />
                {t('dalton:personalIntegrationApproval.submitElicitationButton')}
              </button>
            )}
            <button
              type="button"
              onClick={() => handleElicitationDecline('decline')}
              disabled={!onReject}
              className="press flex items-center gap-1.5 text-sm px-3 py-1.5 rounded-md font-medium disabled:opacity-50"
              style={{
                backgroundColor: 'var(--color-border-muted)',
                color: 'var(--color-text-tertiary)',
              }}
            >
              <X className="h-3.5 w-3.5" />
              {t('dalton:personalIntegrationApproval.declineButton')}
            </button>
            <button
              type="button"
              onClick={() => handleElicitationDecline('cancel')}
              disabled={!onReject}
              className="press flex items-center gap-1.5 text-sm px-3 py-1.5 rounded-md font-medium disabled:opacity-50"
              style={{
                backgroundColor: 'var(--color-border-muted)',
                color: 'var(--color-text-tertiary)',
              }}
            >
              {t('dalton:personalIntegrationApproval.closeCancelButton')}
            </button>
          </div>
        )}
      </div>
    </ResolveSwap>
  );
}
