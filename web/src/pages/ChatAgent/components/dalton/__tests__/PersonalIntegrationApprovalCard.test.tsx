import { fireEvent, render, screen } from '@testing-library/react';
import '@testing-library/jest-dom';
import { afterEach, describe, expect, it, vi } from 'vitest';
import i18n from '@/i18n';
import type { ToolApprovalState } from '@/types/chat';
import { PersonalIntegrationApprovalCard } from '../PersonalIntegrationApprovalCard';

const CJK_RE = /[\u4e00-\u9fff]/;

describe('PersonalIntegrationApprovalCard', () => {
  afterEach(async () => {
    if (i18n.language !== 'en-US') {
      await i18n.changeLanguage('en-US');
    }
  });

  it('renders normalized description, time bounds, and before event details on the confirmation card', () => {
    const data: ToolApprovalState = {
      toolName: 'dalton_calendar',
      server: '',
      tool: 'dalton_calendar',
      actionType: 'dalton_calendar_update_event',
      approvalId: 'appr-1',
      payloadSha256: 'sha-1',
      riskLevel: 'L1',
      requiresSecondConfirm: false,
      actionIndex: 0,
      actionCount: 1,
      status: 'pending',
      reason: null,
      args: {
        provider: 'feishu',
        provider_label: '飞书日历',
        calendar_id: 'primary',
        summary: 'Q4 Strategy Review',
        start_time: '2026-12-04T14:30:00+08:00',
        end_time: '2026-12-04T15:00:00+08:00',
        timezone: 'Asia/Shanghai',
        description: 'Review final Q4 guidance and deck',
        before: {
          summary: 'Q4 Draft Review',
          description: 'Initial notes',
        },
      },
    };

    render(<PersonalIntegrationApprovalCard data={data} onApprove={vi.fn()} onReject={vi.fn()} />);

    expect(screen.getByText('Q4 Strategy Review')).toBeInTheDocument();
    expect(screen.getByTestId('calendar-approval-description')).toHaveTextContent(
      'Review final Q4 guidance and deck',
    );
    expect(screen.getByText(/2026-12-04T14:30:00\+08:00 → 2026-12-04T15:00:00\+08:00/)).toBeInTheDocument();
    expect(
      screen.getByText(
        i18n.t('dalton:personalIntegrationApproval.fieldBeforeDescription', {
          description: 'Initial notes',
        }),
      ),
    ).toBeInTheDocument();
  });

  it('displays original start/end time on delete_event confirmation card', () => {
    const data: ToolApprovalState = {
      toolName: 'dalton_calendar',
      server: '',
      tool: 'dalton_calendar',
      actionType: 'dalton_calendar_delete_event',
      approvalId: 'appr-del-1',
      payloadSha256: 'sha-del-1',
      riskLevel: 'L1',
      requiresSecondConfirm: false,
      actionIndex: 0,
      actionCount: 1,
      status: 'pending',
      reason: null,
      args: {
        provider: 'google',
        provider_label: 'Google 日历',
        calendar_id: 'primary',
        summary: 'Cancelled Sync',
        start_time: '2026-12-05T10:00:00+08:00',
        end_time: '2026-12-05T11:00:00+08:00',
        before: {
          summary: 'Cancelled Sync',
          start_time: '2026-12-05T10:00:00+08:00',
          end_time: '2026-12-05T11:00:00+08:00',
        },
      },
    };

    render(<PersonalIntegrationApprovalCard data={data} onApprove={vi.fn()} onReject={vi.fn()} />);

    expect(
      screen.getByText(i18n.t('dalton:personalIntegrationApproval.titles.deleteEvent')),
    ).toBeInTheDocument();
    expect(screen.getByText('Cancelled Sync')).toBeInTheDocument();
    expect(
      screen.getByText(/2026-12-05T10:00:00\+08:00 → 2026-12-05T11:00:00\+08:00/),
    ).toBeInTheDocument();
  });

  it('shows the main calendar name, attendees, and invite notice on a delete card', () => {
    const data: ToolApprovalState = {
      toolName: 'dalton_calendar',
      server: '',
      tool: 'dalton_calendar',
      actionType: 'dalton_calendar_delete_event',
      approvalId: 'appr-del-2',
      payloadSha256: 'sha-del-2',
      riskLevel: 'L2',
      requiresSecondConfirm: true,
      actionIndex: 0,
      actionCount: 1,
      status: 'pending',
      reason: null,
      args: {
        provider: 'google',
        provider_label: 'Google 日历',
        calendar_id: 'primary',
        summary: 'Partner Call',
        external_attendees: ['bob@partner.com'],
        before: {
          summary: 'Partner Call',
          location: 'Room 5',
          attendees: [{ email: 'alice@example.com', self: true }, { email: 'bob@partner.com' }],
        },
      },
    };

    render(<PersonalIntegrationApprovalCard data={data} onApprove={vi.fn()} onReject={vi.fn()} />);

    expect(
      screen.getByText(
        i18n.t('dalton:personalIntegrationApproval.fieldCalendar', {
          calendar: i18n.t('dalton:personalIntegrationApproval.primaryCalendar'),
        }),
      ),
    ).toBeInTheDocument();
    expect(screen.getByTestId('calendar-approval-delete-attendees')).toHaveTextContent(
      i18n.t('dalton:personalIntegrationApproval.fieldAttendees', { list: 'bob@partner.com' }),
    );
    expect(screen.getByTestId('l2-attendees-warning')).toHaveTextContent(
      i18n.t('dalton:personalIntegrationApproval.l2WarningTitle'),
    );
  });

  it('shows the series scope and rules on a recurring delete card and skips empty fields', () => {
    const data: ToolApprovalState = {
      toolName: 'dalton_calendar',
      server: '',
      tool: 'dalton_calendar',
      actionType: 'dalton_calendar_delete_event',
      approvalId: 'appr-del-3',
      payloadSha256: 'sha-del-3',
      riskLevel: 'L1',
      requiresSecondConfirm: false,
      actionIndex: 0,
      actionCount: 1,
      status: 'pending',
      reason: null,
      args: {
        provider: 'google',
        provider_label: 'Google 日历',
        calendar_id: 'primary',
        summary: 'Weekly',
        location: '',
        description: '',
        recurrence: ['RRULE:FREQ=WEEKLY;BYDAY=MO'],
        recurrence_scope: 'series',
        before: { summary: 'Weekly' },
      },
    };

    render(<PersonalIntegrationApprovalCard data={data} onApprove={vi.fn()} onReject={vi.fn()} />);

    const recurrence = screen.getByTestId('calendar-approval-recurrence');
    expect(recurrence).toHaveTextContent(
      i18n.t('dalton:personalIntegrationApproval.recurrenceScope.seriesDelete'),
    );
    expect(recurrence).toHaveTextContent(
      i18n.t('dalton:personalIntegrationApproval.fieldRecurrenceRules', {
        rules: 'RRULE:FREQ=WEEKLY;BYDAY=MO',
      }),
    );
    expect(screen.queryByTestId('calendar-approval-location')).not.toBeInTheDocument();
    expect(screen.queryByTestId('calendar-approval-description')).not.toBeInTheDocument();
  });

  it('displays cleared description, removed reminders, and default reminder toggles on update_event card', () => {
    const baseArgs = {
      provider: 'google',
      provider_label: 'Google 日历',
      calendar_id: 'primary',
      summary: 'Weekly Review',
      start_time: '2026-12-06T09:00:00+08:00',
      end_time: '2026-12-06T10:00:00+08:00',
    };

    const { rerender } = render(
      <PersonalIntegrationApprovalCard
        data={{
          toolName: 'dalton_calendar',
          server: '',
          tool: 'dalton_calendar',
          actionType: 'dalton_calendar_update_event',
          approvalId: 'appr-upd-clear',
          payloadSha256: 'sha-upd-clear',
          riskLevel: 'L1',
          requiresSecondConfirm: false,
          actionIndex: 0,
          actionCount: 1,
          status: 'pending',
          reason: null,
          args: {
            ...baseArgs,
            description: '',
            description_set: true,
            location: '',
            location_set: true,
            reminders: [],
            reminders_set: true,
          },
        }}
        onApprove={vi.fn()}
        onReject={vi.fn()}
      />,
    );

    expect(screen.getByTestId('calendar-approval-description')).toHaveTextContent(
      i18n.t('dalton:personalIntegrationApproval.clearDescription'),
    );
    expect(screen.getByTestId('calendar-approval-location')).toHaveTextContent(
      i18n.t('dalton:personalIntegrationApproval.clearLocation'),
    );
    expect(screen.getByTestId('calendar-approval-reminders')).toHaveTextContent(
      i18n.t('dalton:personalIntegrationApproval.reminderRemoveAll'),
    );

    rerender(
      <PersonalIntegrationApprovalCard
        data={{
          toolName: 'dalton_calendar',
          server: '',
          tool: 'dalton_calendar',
          actionType: 'dalton_calendar_update_event',
          approvalId: 'appr-upd-default-on',
          payloadSha256: 'sha-upd-default-on',
          riskLevel: 'L1',
          requiresSecondConfirm: false,
          actionIndex: 0,
          actionCount: 1,
          status: 'pending',
          reason: null,
          args: {
            ...baseArgs,
            use_default_reminders: true,
          },
        }}
        onApprove={vi.fn()}
        onReject={vi.fn()}
      />,
    );
    expect(screen.getByTestId('calendar-approval-reminders')).toHaveTextContent(
      i18n.t('dalton:personalIntegrationApproval.reminderDefaultOn'),
    );

    rerender(
      <PersonalIntegrationApprovalCard
        data={{
          toolName: 'dalton_calendar',
          server: '',
          tool: 'dalton_calendar',
          actionType: 'dalton_calendar_update_event',
          approvalId: 'appr-upd-default-off',
          payloadSha256: 'sha-upd-default-off',
          riskLevel: 'L1',
          requiresSecondConfirm: false,
          actionIndex: 0,
          actionCount: 1,
          status: 'pending',
          reason: null,
          args: {
            ...baseArgs,
            use_default_reminders: false,
          },
        }}
        onApprove={vi.fn()}
        onReject={vi.fn()}
      />,
    );
    expect(screen.getByTestId('calendar-approval-reminders')).toHaveTextContent(
      i18n.t('dalton:personalIntegrationApproval.reminderDefaultOff'),
    );
  });

  it('displays actual attendee changes (including clearing all attendees) separately from L2 notification recipients', () => {
    const { rerender } = render(
      <PersonalIntegrationApprovalCard
        data={{
          toolName: 'dalton_calendar',
          server: '',
          tool: 'dalton_calendar',
          actionType: 'dalton_calendar_update_event',
          approvalId: 'appr-upd-clear-att',
          payloadSha256: 'sha-upd-clear-att',
          riskLevel: 'L2',
          requiresSecondConfirm: true,
          actionIndex: 0,
          actionCount: 1,
          status: 'pending',
          reason: null,
          args: {
            provider: 'google',
            provider_label: 'Google 日历',
            calendar_id: 'primary',
            summary: 'Team Sync',
            attendees: [],
            attendees_set: true,
            attendees_added: [],
            attendees_removed: ['bob@example.com', 'carol@example.com'],
            attendees_cleared: true,
            before_attendees: ['bob@example.com', 'carol@example.com'],
            external_attendees: ['bob@example.com', 'carol@example.com'],
            before: {
              summary: 'Team Sync',
              attendees: [{ email: 'bob@example.com' }, { email: 'carol@example.com' }],
            },
            normalized_payload: {
              calendarId: 'primary',
              eventId: 'ev-1',
              attendees: [],
            },
          },
        }}
        onApprove={vi.fn()}
        onReject={vi.fn()}
      />,
    );

    const sep = i18n.t('dalton:personalIntegrationApproval.listSeparator');
    const attendeesBlock = screen.getByTestId('calendar-approval-attendees');
    expect(attendeesBlock).toHaveTextContent(
      i18n.t('dalton:personalIntegrationApproval.attendeesCleared'),
    );
    expect(attendeesBlock).toHaveTextContent(`bob@example.com${sep}carol@example.com`);
    expect(screen.getByTestId('l2-attendees-warning')).toHaveTextContent(
      `bob@example.com${sep}carol@example.com`,
    );

    rerender(
      <PersonalIntegrationApprovalCard
        data={{
          toolName: 'dalton_calendar',
          server: '',
          tool: 'dalton_calendar',
          actionType: 'dalton_calendar_update_event',
          approvalId: 'appr-upd-diff-att',
          payloadSha256: 'sha-upd-diff-att',
          riskLevel: 'L2',
          requiresSecondConfirm: true,
          actionIndex: 0,
          actionCount: 1,
          status: 'pending',
          reason: null,
          args: {
            provider: 'google',
            provider_label: 'Google 日历',
            calendar_id: 'primary',
            summary: 'Team Sync',
            attendees: ['bob@example.com', 'dave@example.com'],
            attendees_set: true,
            attendees_added: ['dave@example.com'],
            attendees_removed: ['carol@example.com'],
            attendees_cleared: false,
            before_attendees: ['bob@example.com', 'carol@example.com'],
            external_attendees: ['bob@example.com', 'carol@example.com', 'dave@example.com'],
          },
        }}
        onApprove={vi.fn()}
        onReject={vi.fn()}
      />,
    );

    const diffBlock = screen.getByTestId('calendar-approval-attendees');
    expect(diffBlock).toHaveTextContent(
      i18n.t('dalton:personalIntegrationApproval.fieldAttendeesAdded', {
        list: 'dave@example.com',
      }),
    );
    expect(diffBlock).toHaveTextContent(
      i18n.t('dalton:personalIntegrationApproval.fieldAttendeesRemoved', {
        list: 'carol@example.com',
      }),
    );
    expect(diffBlock).toHaveTextContent(
      i18n.t('dalton:personalIntegrationApproval.fieldAttendeesAfter', {
        list: `bob@example.com${sep}dave@example.com`,
      }),
    );
  });

  it('does not show clearing all attendees when the update sends no attendee change', () => {
    render(
      <PersonalIntegrationApprovalCard
        data={{
          toolName: 'dalton_calendar',
          server: '',
          tool: 'dalton_calendar',
          actionType: 'dalton_calendar_update_event',
          approvalId: 'appr-upd-noop-att',
          payloadSha256: 'sha-upd-noop-att',
          riskLevel: 'L1',
          requiresSecondConfirm: false,
          actionIndex: 0,
          actionCount: 1,
          status: 'pending',
          reason: null,
          args: {
            provider: 'google',
            provider_label: 'Google 日历',
            calendar_id: 'primary',
            summary: 'Solo Focus',
            attendees: [],
            attendees_set: true,
            attendees_added: [],
            attendees_removed: [],
            attendees_cleared: false,
            before_attendees: [],
          },
        }}
        onApprove={vi.fn()}
        onReject={vi.fn()}
      />,
    );

    expect(screen.getByTestId('calendar-approval-attendees')).not.toHaveTextContent(
      i18n.t('dalton:personalIntegrationApproval.attendeesCleared'),
    );
  });

  it('prompts user to verify in calendar with server message in zh-CN when write_result_unconfirmed', async () => {
    await i18n.changeLanguage('zh-CN');
    const serverMessage = '新建日程请求已发出但未能核实是否生效，请前往你的日历中确认后再决定是否重试。';
    const { rerender } = render(
      <PersonalIntegrationApprovalCard
        data={{
          toolName: 'dalton_calendar',
          server: '',
          tool: 'dalton_calendar',
          actionType: 'dalton_calendar_create_event',
          approvalId: 'appr-unconfirmed',
          payloadSha256: 'sha-unconfirmed',
          riskLevel: 'L1',
          requiresSecondConfirm: false,
          actionIndex: 0,
          actionCount: 1,
          status: 'approved',
          reason: null,
          args: {
            provider: 'google',
            provider_label: 'Google 日历',
            calendar_id: 'primary',
            summary: 'Board Dinner',
          },
        }}
        toolResultContent={JSON.stringify({
          ok: false,
          error: 'write_result_unconfirmed',
          status: 'unconfirmed',
          message: serverMessage,
        })}
      />,
    );

    expect(
      screen.getByText(
        i18n.t('dalton:personalIntegrationApproval.statusUnconfirmed', {
          title: i18n.t('dalton:personalIntegrationApproval.titles.createEvent'),
        }),
      ),
    ).toBeInTheDocument();
    expect(screen.getByTestId('calendar-write-unconfirmed-notice')).toHaveTextContent(serverMessage);
    fireEvent.click(screen.getByRole('button', { name: /操作结果待确认/ }));
    expect(screen.getByText('平台：Google 日历')).toBeInTheDocument();

    const feishuPartialMsg =
      '日程已创建（事件 ID：evt-feishu-1），但添加参会人请求未收到明确结果。请先到飞书日历核对该日程的参会人是否已加上，不要重复新建日程。';
    rerender(
      <PersonalIntegrationApprovalCard
        data={{
          toolName: 'dalton_calendar',
          server: '',
          tool: 'dalton_calendar',
          actionType: 'dalton_calendar_create_event',
          approvalId: 'appr-feishu-partial',
          payloadSha256: 'sha-feishu-partial',
          riskLevel: 'L2',
          requiresSecondConfirm: true,
          actionIndex: 0,
          actionCount: 1,
          status: 'approved',
          reason: null,
          args: {
            provider: 'feishu',
            provider_label: '飞书日历',
            calendar_id: 'primary',
            summary: 'Team Sync',
          },
        }}
        toolResultContent={JSON.stringify({
          ok: false,
          partial_success: true,
          error: 'write_result_unconfirmed',
          status: 'event_created_attendees_unconfirmed',
          event_id: 'evt-feishu-1',
          message: feishuPartialMsg,
        })}
      />,
    );

    expect(screen.getByTestId('calendar-write-unconfirmed-notice')).toHaveTextContent(feishuPartialMsg);
    expect(screen.getByText('平台：飞书日历')).toBeInTheDocument();
  });

  it('renders no Chinese characters in English locale with real backend payloads and toggles second confirm via CheckboxChoice', async () => {
    await i18n.changeLanguage('en-US');
    const onApprove = vi.fn();

    const { container, rerender } = render(
      <PersonalIntegrationApprovalCard
        data={{
          toolName: 'dalton_calendar',
          server: '',
          tool: 'dalton_calendar',
          actionType: 'dalton_calendar_update_event',
          approvalId: 'appr-en-1',
          payloadSha256: 'sha-en-1',
          riskLevel: 'L2',
          requiresSecondConfirm: true,
          actionIndex: 0,
          actionCount: 1,
          status: 'pending',
          reason: null,
          args: {
            provider: 'feishu',
            provider_label: '飞书日历',
            calendar_id: 'primary',
            account_email: 'alice@example.com',
            summary: 'Quarterly Review',
            start_time: '2026-12-06T09:00:00Z',
            end_time: '2026-12-06T10:00:00Z',
            timezone: 'UTC',
            location: '',
            location_set: true,
            description: '',
            description_set: true,
            reminders: [{ method: 'email', minutes: 15 }, { minutes: 5 }],
            recurrence: ['RRULE:FREQ=WEEKLY'],
            recurrence_scope: 'series',
            attendees: ['bob@example.com', 'dave@example.com'],
            attendees_set: true,
            attendees_added: ['dave@example.com'],
            attendees_removed: ['carol@example.com'],
            before_attendees: ['bob@example.com', 'carol@example.com'],
            external_attendees: ['bob@example.com', 'dave@example.com'],
            before: {
              summary: 'Old Review',
              location: 'Room A',
              description: 'Old notes',
              start: { dateTime: '2026-12-05T09:00:00Z' },
              end: { dateTime: '2026-12-05T10:00:00Z' },
            },
          },
        }}
        onApprove={onApprove}
        onReject={vi.fn()}
      />,
    );

    expect(container.textContent).not.toMatch(CJK_RE);
    expect(screen.getByText('Feishu Calendar · L2')).toBeInTheDocument();
    expect(screen.getByTestId('l2-attendees-warning')).toHaveTextContent(
      'calendar notifications',
    );
    const reasonInput = screen.getByRole('textbox');
    expect(reasonInput).not.toHaveAttribute('placeholder', expect.stringMatching(CJK_RE));
    expect(reasonInput).not.toHaveAttribute('aria-label', expect.stringMatching(CJK_RE));

    const checkbox = screen.getByRole('checkbox');
    const confirmBtn = screen.getByRole('button', {
      name: i18n.t('dalton:personalIntegrationApproval.approveButton'),
    });
    expect(confirmBtn).toBeDisabled();
    fireEvent.click(checkbox);
    expect(confirmBtn).toBeEnabled();
    fireEvent.click(confirmBtn);
    expect(onApprove).toHaveBeenCalledWith({
      secondConfirmAcknowledged: true,
      confirmedPayloadSha256: 'sha-en-1',
    });

    rerender(
      <PersonalIntegrationApprovalCard
        data={{
          toolName: 'dalton_google_mcp_elicitation',
          server: '',
          tool: 'dalton_google_mcp_elicitation',
          actionType: 'dalton_google_mcp_elicitation',
          approvalId: 'appr-en-elicit',
          riskLevel: 'L1',
          requiresSecondConfirm: false,
          actionIndex: 0,
          actionCount: 1,
          status: 'pending',
          reason: null,
          args: { provider: 'google', provider_label: 'Google 日历' },
          inputRequests: {
            req1: {
              params: {
                message: 'Please confirm your choice',
                requestedSchema: {
                  properties: { note: { title: 'Note', type: 'string' } },
                },
              },
            },
          },
        }}
        onApprove={vi.fn()}
        onReject={vi.fn()}
      />,
    );
    expect(container.textContent).not.toMatch(CJK_RE);
    expect(screen.getByText('Google Calendar · L1')).toBeInTheDocument();

    rerender(
      <PersonalIntegrationApprovalCard
        data={{
          toolName: 'dalton_calendar',
          server: '',
          tool: 'dalton_calendar',
          actionType: 'dalton_calendar_create_event',
          approvalId: 'appr-en-unconfirmed',
          riskLevel: 'L1',
          requiresSecondConfirm: false,
          actionIndex: 0,
          actionCount: 1,
          status: 'approved',
          reason: null,
          args: {
            provider: 'google',
            provider_label: 'Google 日历',
            summary: 'Board Call',
          },
        }}
        toolResultContent={JSON.stringify({
          ok: false,
          error: 'write_result_unconfirmed',
          status: 'unconfirmed',
          message: '新建日程请求已发出，但没有收到明确结果。请先到你的日历里核对是否已生效，确认没有生效再让我重试，避免重复写入。',
        })}
      />,
    );
    expect(container.textContent).not.toMatch(CJK_RE);
    expect(screen.getByTestId('calendar-write-unconfirmed-notice')).toHaveTextContent(
      i18n.t('dalton:personalIntegrationApproval.unconfirmedWriteResult'),
    );

    rerender(
      <PersonalIntegrationApprovalCard
        data={{
          toolName: 'dalton_calendar',
          server: '',
          tool: 'dalton_calendar',
          actionType: 'dalton_calendar_create_event',
          approvalId: 'appr-en-feishu-attendees',
          riskLevel: 'L2',
          requiresSecondConfirm: true,
          actionIndex: 0,
          actionCount: 1,
          status: 'approved',
          reason: null,
          args: {
            provider: 'feishu',
            provider_label: '飞书日历',
            summary: 'Partner Sync',
          },
        }}
        toolResultContent={JSON.stringify({
          ok: false,
          partial_success: true,
          error: 'write_result_unconfirmed',
          status: 'event_created_attendees_unconfirmed',
          event_id: 'evt-feishu-1',
          message:
            '日程已创建（事件 ID：evt-feishu-1），但添加参会人请求未收到明确结果。请先到飞书日历核对该日程的参会人是否已加上，不要重复新建日程。',
        })}
      />,
    );
    expect(container.textContent).not.toMatch(CJK_RE);
    const attendeesNotice = screen.getByTestId('calendar-write-unconfirmed-notice');
    expect(attendeesNotice).toHaveTextContent(
      i18n.t('dalton:personalIntegrationApproval.unconfirmedAttendeesWithId', { eventId: 'evt-feishu-1' }),
    );
    expect(attendeesNotice).toHaveTextContent('evt-feishu-1');

    rerender(
      <PersonalIntegrationApprovalCard
        data={{
          toolName: 'dalton_calendar',
          server: '',
          tool: 'dalton_calendar',
          actionType: 'dalton_calendar_create_event',
          approvalId: 'appr-en-lost',
          riskLevel: 'L1',
          requiresSecondConfirm: false,
          actionIndex: 0,
          actionCount: 1,
          status: 'approved',
          reason: null,
          args: { provider: 'google', provider_label: 'Google 日历', summary: 'Board Call' },
        }}
        resultLost
      />,
    );
    expect(container.textContent).not.toMatch(CJK_RE);

    rerender(
      <PersonalIntegrationApprovalCard
        data={{
          toolName: 'dalton_mail_send',
          server: '',
          tool: 'dalton_mail_send',
          actionType: 'dalton_mail_send',
          approvalId: 'appr-en-mail',
          riskLevel: 'L2',
          requiresSecondConfirm: true,
          actionIndex: 0,
          actionCount: 1,
          status: 'pending',
          reason: null,
          args: { provider: 'custom', provider_label: 'Custom Mail' },
        }}
        onApprove={vi.fn()}
        onReject={vi.fn()}
      />,
    );
    expect(screen.getByText('Custom Mail · L2')).toBeInTheDocument();
  });
});
