import { useTranslation } from 'react-i18next';
import { Copy } from 'lucide-react';

import { toast } from '@/components/ui/use-toast';
import { getDaltonPublicConfig } from '@/config/publicConfig';
import { copyText } from '@/lib/clipboard';
import { isWindows } from '@/pages/ChatAgent/components/machineArt/machine';
import type { Computer } from '@/types/api';

type System = 'windows' | 'mac' | 'linux';

/**
 * A workspace's folder as its owner opens it. On a PC the workspaces are in
 * the Linux environment the app set up there, whose one account is `agent`
 * and which File Explorer opens by the name the server gives.
 */
export function workspaceFolder(
  computer: Pick<Computer, 'root_dir' | 'ssh'>,
  dirName: string,
): { path: string; system: System } {
  const path = `${computer.root_dir.replace(/\/+$/, '')}/${dirName}`;
  const { ssh } = computer;
  const environment = getDaltonPublicConfig().windows_environment;
  if (environment && isWindows(ssh) && ssh?.username === 'agent') {
    return { path: `\\\\wsl$\\${environment}${path.replaceAll('/', '\\')}`, system: 'windows' };
  }
  return { path, system: ssh?.os === 'Darwin' ? 'mac' : 'linux' };
}

/** Under the file list: the folder these files are in, copied by a click so its owner can open it. */
export default function WorkspaceFolder({ computer, dirName }: { computer: Computer; dirName: string }) {
  const { t } = useTranslation('dalton');
  const { path, system } = workspaceFolder(computer, dirName);
  const hint = { windows: t('ownComputer.openOnWindows'), mac: t('ownComputer.openOnMac'), linux: undefined }[system];
  const copy = () => {
    copyText(path).then(
      () => toast({ title: t('ownComputer.folderCopied'), description: hint }),
      () => toast({ variant: 'destructive', title: t('ownComputer.folderCopyFailed') }),
    );
  };
  return (
    <button
      type="button"
      onClick={copy}
      title={t('ownComputer.copyFolder')}
      aria-label={`${t('ownComputer.copyFolder')} ${path}`}
      className="tap-target flex w-full shrink-0 items-start gap-1.5 border-t border-[var(--color-border-muted)] px-2 py-1.5 text-left text-xs text-[var(--color-text-tertiary)] hover:text-[var(--color-text-secondary)] max-md:pb-[max(0.375rem,env(safe-area-inset-bottom,0px))]"
      data-testid="workspace-folder"
    >
      <span className="min-w-0 flex-1 break-all">{path}</span>
      <Copy className="mt-0.5 h-3 w-3 shrink-0" aria-hidden="true" />
    </button>
  );
}
