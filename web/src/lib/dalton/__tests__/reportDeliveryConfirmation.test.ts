import { afterEach, describe, expect, it, vi } from 'vitest';
import { api } from '@/api/client';
import {
  isReportDeliveryPrecheckError,
  precheckReportDeliveryConfirmation,
} from '../reportDeliveryConfirmation';

afterEach(() => {
  vi.restoreAllMocks();
});

describe('precheckReportDeliveryConfirmation', () => {
  it('tags rejected precheck requests so AutomationInlineForm can distinguish them from mutation errors', async () => {
    const httpErr = Object.assign(new Error('Forbidden'), {
      response: { status: 403, data: { detail: '目标群未授权' } },
    });
    vi.spyOn(api, 'post').mockRejectedValueOnce(httpErr);

    let caught: unknown = null;
    try {
      await precheckReportDeliveryConfirmation({
        action: 'create',
        name: 'Test',
        instruction: 'Run.',
        report_profile: { profile: 'daily-filing-alert', report_targets: ['feishu:chat:oc_1'] },
      });
    } catch (err) {
      caught = err;
    }

    expect(caught).toBe(httpErr);
    expect(isReportDeliveryPrecheckError(caught)).toBe(true);
    expect(isReportDeliveryPrecheckError(new Error('plain mutation error'))).toBe(false);
  });
});
