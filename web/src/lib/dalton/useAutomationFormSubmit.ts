import { useCallback, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { toast } from '@/components/ui/use-toast';
import { isReportDeliveryPrecheckError } from './reportDeliveryConfirmation';

export function useAutomationFormSubmit<T>(onSubmit: (submission: T) => Promise<void> | void) {
  const { t } = useTranslation();
  const inFlightRef = useRef(false);
  const [submitting, setSubmitting] = useState(false);

  const runSubmit = useCallback(
    (submission: T, onError: (err: unknown) => void) => {
      if (inFlightRef.current) return;
      inFlightRef.current = true;
      setSubmitting(true);
      let pending: Promise<void>;
      try {
        pending = Promise.resolve(onSubmit(submission));
      } catch (err) {
        pending = Promise.reject(err);
      }
      void pending
        .catch((err: unknown) => {
          if (isReportDeliveryPrecheckError(err)) {
            toast({
              variant: 'destructive',
              description: t('automation:reportDeliveryPrecheckFailed'),
            });
            return;
          }
          onError(err);
        })
        .finally(() => {
          inFlightRef.current = false;
          setSubmitting(false);
        });
    },
    [onSubmit, t],
  );

  return { submitting, runSubmit };
}
