/**
 * Search index entry for the per-device restore-page-tabs preference under
 * Settings -> General -> Display, gated on the `page_tabs` feature flag.
 */
export const DALTON_RESTORE_PAGE_TABS_SETTINGS = {
  restorePageTabs: {
    section: 'general',
    anchor: 'restore-page-tabs',
    labelKey: 'settings:dalton.restorePageTabs',
    descKey: 'settings:dalton.restorePageTabsDesc',
    feature: 'page_tabs',
    keywords: '重新打开 恢复 上次 标签页 reopen restore page tabs',
  },
} as const;
