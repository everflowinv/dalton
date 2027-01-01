import { lazy, Suspense } from 'react';
import { isDaltonBuild } from '@/config/brand';
import { withCopy } from '@/i18n';
import { clientOs } from '@/lib/clientOs';
import { providerIsOwnMachine } from '@/pages/ChatAgent/components/providerUi';
import type { Computer } from '@/types/api';

const OwnComputerNotice = lazy(withCopy(() => import('./OwnComputerNotice'), ['dalton']));
const MissingNode = lazy(withCopy(() => import('./MissingNode'), ['dalton']));
const WorkspaceFolder = lazy(withCopy(() => import('./WorkspaceFolder'), ['dalton']));
const MacCommandHint = lazy(withCopy(() => import('./MacCommandHint'), ['dalton']));
const MoveToOwnComputerNotice = lazy(withCopy(() => import('./MoveToOwnComputerNotice'), ['dalton']));

export function OwnComputerNoticeSlot() {
  return isDaltonBuild ? <Suspense fallback={null}><OwnComputerNotice /></Suspense> : null;
}

/** Whether a new computer's form opens on the SSH command: the desktop app cannot add this Mac here. */
export function startsWithMacCommand(): boolean {
  return isDaltonBuild && clientOs() === 'mac';
}

/** Which command a Mac takes, beside the one shown. */
export function MacCommandHintSlot({ method }: { method: 'ssh' | 'helper' | null }) {
  return isDaltonBuild && method ? <Suspense fallback={null}><MacCommandHint method={method} /></Suspense> : null;
}

/** What a machine lacks, as the server words it, with the one about Node said in the reader's language. */
export function ComputerProblemSlot({ text }: { text: string }) {
  return isDaltonBuild && /^Node is not installed for /.test(text) ? <Suspense fallback={text}><MissingNode /></Suspense> : text;
}

/** Where a workspace on the member's own computer keeps its files, under the file list. */
export function WorkspaceFolderSlot({ computer, dirName }: { computer?: Computer | null; dirName?: string | null }) {
  return isDaltonBuild && computer?.root_dir && dirName && providerIsOwnMachine(computer.kind)
    ? <Suspense fallback={null}><WorkspaceFolder computer={computer} dirName={dirName} /></Suspense> : null;
}

/** Notice shown in MoveComputerDialog when moving workspaces onto the member's own machine. */
export function MoveToOwnComputerNoticeSlot({ target }: { target?: Computer | null }) {
  return isDaltonBuild && target && providerIsOwnMachine(target.kind)
    ? <Suspense fallback={null}><MoveToOwnComputerNotice target={target} /></Suspense> : null;
}
