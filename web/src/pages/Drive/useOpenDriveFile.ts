import { useDriveEntry, useDriveVersions } from '@/hooks/useDrive';
import type { DriveEntry } from '@/types/drive';
import { useDriveBody } from './driveBody';
import { resolveFileView, type FileAddress } from './memoMarks';
import { useDriveEditor } from './useDriveEditor';

/**
 * One open Drive file as the page and the panel's Drive tab both show it:
 * its entry, its versions, the view the address names as the file reads it,
 * its head's body and its editor. `listed` seeds the entry from a fresh
 * folder listing.
 */
export function useOpenDriveFile(space: string | null, file: string | null, at: FileAddress, listed?: DriveEntry, keepsVersions = false) {
  const entry = useDriveEntry(space, file, listed);
  const fileEntry = entry.data?.kind === 'file' ? entry.data : undefined;
  // DALTON-HOOK(drive-long-history): the address as the open file reads it;
  // ordinary files also retain long history, old-version deep links (?v=), and
  // the restore bar. What the file cannot show (the head as a version, a
  // comparison against the same or an unkept version, a tab it has no view
  // for) is dropped from the address by the caller.
  const versions = useDriveVersions(space, fileEntry?.id ?? null, !!fileEntry);
  const kept = versions.data?.versions.map((v) => v.seq);
  const shown = resolveFileView(fileEntry, at, false, kept, keepsVersions);
  const head = useDriveBody(space, fileEntry ?? null, null);
  const editor = useDriveEditor(space, file, fileEntry, head, shown.view === 'document' && shown.version === null);
  // An open editor is the document, whatever the address names.
  const fileView = editor.session ? resolveFileView(fileEntry, at, true, kept, keepsVersions) : shown;
  // Read, and not a read that failed: a version saved since the last look is
  // not one the address is wrong to name.
  const settled = !entry.isFetching && !versions.isFetching && !entry.isError && !versions.isError;
  return { entry, fileEntry, versions, shown, head, editor, fileView, settled };
}
