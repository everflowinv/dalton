import { useMutation } from '@tanstack/react-query';
import { Button } from '@/components/ui/button';
import { markAllThreadsRead, useHasUnread } from './markAllRead';

/** Marks every finished thread read; drawn only while something is unread.
 *  `panel` draws it as the menu bar panel's section links are drawn. */
export function MarkAllReadButton({ label, panel = false }: { label: string; panel?: boolean }) {
  const unread = useHasUnread();
  const mark = useMutation({ mutationFn: markAllThreadsRead });
  if (!unread) return null;
  const press = { type: 'button', disabled: mark.isPending, onClick: () => mark.mutate() } as const;
  return panel
    ? <button {...press} className="mb-aside-link">{label}</button>
    : <Button {...press} variant="outline" size="sm" className="w-full">{label}</Button>;
}
