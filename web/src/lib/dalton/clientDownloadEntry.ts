import { Download } from 'lucide-react';
import { isDaltonBuild } from '@/config/brand';
import { DESKTOP_DOWNLOAD_URL } from '@/config/supportLinks';

/** The Help entry that opens the apps' download page; none where the build has no page. */
export const CLIENT_DOWNLOAD_HELP_ITEMS = isDaltonBuild && DESKTOP_DOWNLOAD_URL
  ? [{ href: DESKTOP_DOWNLOAD_URL, icon: Download, labelKey: 'sidebar.downloadApps' }]
  : [];

/** Dalton's wording for the checklist's app task, which covers phones too. With no
 *  signal of its own, opening the page completes it. */
export const CLIENT_DOWNLOAD_TASK = isDaltonBuild
  ? { titleKey: 'sidebar.downloadApps', descKey: 'sidebar.downloadAppsDesc', doneWhen: undefined }
  : {};
