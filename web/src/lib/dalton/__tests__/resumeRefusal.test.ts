// @vitest-environment node
import { describe, expect, it } from 'vitest';
import enCatalog from '@/locales/chatView/en-US.json';
import zhCatalog from '@/locales/chatView/zh-CN.json';
import { NO_STANDING } from '@/lib/accountRules';
import { readTurnFailure } from '@/pages/ChatAgent/session/turnFailure';

describe('Dalton resume refusal localization', () => {
  it('localizes catalog_route_changed as an answered notice banner in both en-US and zh-CN catalogs', () => {
    const serverChinese = '这个回合中断期间团队模型配置发生了变化，请重新发送消息';

    for (const [catalog, expected] of [
      [enCatalog, enCatalog.chat.catalogRouteChanged],
      [zhCatalog, zhCatalog.chat.catalogRouteChanged],
    ] as const) {
      const t = (key: string) => (key === 'chatView:chat.catalogRouteChanged' ? catalog.chat.catalogRouteChanged : key);
      expect(
        readTurnFailure(
          Object.assign(new Error(serverChinese), {
            status: 400,
            errorInfo: { type: 'catalog_route_changed', code: 'catalog_route_changed', message: serverChinese },
          }),
          { t, standing: NO_STANDING, workspaceId: 'ws-1' },
        ),
      ).toEqual({
        banner: { message: expected, kind: 'notice' },
        answered: true,
        holdsDraft: false,
        reread: null,
      });
      expect(
        readTurnFailure(
          Object.assign(new Error(serverChinese), {
            status: 400,
            errorInfo: { code: 'catalog_route_changed' },
          }),
          { t, standing: NO_STANDING, workspaceId: 'ws-1' },
        ),
      ).toEqual({
        banner: { message: expected, kind: 'notice' },
        answered: true,
        holdsDraft: false,
        reread: null,
      });
    }
    expect(enCatalog.chat.catalogRouteChanged).not.toMatch(/[\u4e00-\u9fff]/);
    expect(zhCatalog.chat.catalogRouteChanged).toMatch(/[\u4e00-\u9fff]/);
  });

  it('localizes resume_verification_unavailable in both en-US and zh-CN catalogs while keeping Retry', () => {
    const serverChinese = '暂时无法校验该回合的模型配置，请稍后重试。';

    for (const [catalog, expected] of [
      [enCatalog, enCatalog.chat.resumeVerificationUnavailable],
      [zhCatalog, zhCatalog.chat.resumeVerificationUnavailable],
    ] as const) {
      const t = (key: string) => (key === 'chatView:chat.resumeVerificationUnavailable' ? catalog.chat.resumeVerificationUnavailable : key);
      expect(
        readTurnFailure(
          Object.assign(new Error(serverChinese), {
            status: 503,
            errorInfo: {
              type: 'resume_verification_unavailable',
              code: 'resume_verification_unavailable',
              message: serverChinese,
            },
          }),
          { t, standing: NO_STANDING, workspaceId: 'ws-1' },
        ),
      ).toEqual({
        banner: expected,
        answered: false,
        holdsDraft: false,
        reread: null,
      });
    }
    expect(enCatalog.chat.resumeVerificationUnavailable).not.toMatch(/[\u4e00-\u9fff]/);
    expect(zhCatalog.chat.resumeVerificationUnavailable).toMatch(/[\u4e00-\u9fff]/);
  });
});
