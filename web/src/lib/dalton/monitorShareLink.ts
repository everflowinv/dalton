import { toast } from '@/components/ui/use-toast';
import { copyText } from '@/lib/clipboard';

/** Copy a monitor share link: copied state for two seconds, toast on failure (and on success when given). */
export function copyMonitorShareLink(
  url: string,
  setCopied: (copied: boolean) => void,
  failureMessage: string,
  successMessage?: string,
): Promise<void> {
  return copyText(url).then(
    () => {
      setCopied(true);
      if (successMessage) {
        toast({ description: successMessage });
      }
      window.setTimeout(() => setCopied(false), 2000);
    },
    () => {
      setCopied(false);
      toast({ description: failureMessage, variant: 'destructive' });
    },
  );
}
