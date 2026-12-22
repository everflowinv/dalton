import React, { useCallback } from 'react';
import { Share2 } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { Button } from '@/components/ui/button';
import { isDaltonBuild } from '@/config/brand';
import { useIsMobile } from '@/hooks/useIsMobile';
import { isNativeShareSupported, shareUrlNative } from '@/lib/dalton/iosStandaloneShare';

interface ThreadNativeShareButtonProps {
  getShareUrl: () => string | null;
  disabled?: boolean;
}

/** Mobile-only native Web Share entry shown in Dalton builds when `navigator.share` is available. */
export function ThreadNativeShareButton({
  getShareUrl,
  disabled = false,
}: ThreadNativeShareButtonProps): React.ReactElement | null {
  const { t } = useTranslation();
  const isMobile = useIsMobile();

  const handleShare = useCallback(() => {
    const url = getShareUrl();
    if (!url) return;
    void shareUrlNative(url, document.title || undefined);
  }, [getShareUrl]);

  if (!isDaltonBuild || !isMobile || !isNativeShareSupported()) return null;

  return (
    <Button
      type="button"
      variant="outline"
      size="sm"
      onClick={handleShare}
      disabled={disabled}
      className="h-9 w-full gap-2 text-xs"
    >
      <Share2 className="h-3.5 w-3.5 shrink-0" />
      <span>{t('filePanel:share.nativeShare')}</span>
    </Button>
  );
}
