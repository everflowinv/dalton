/** Where a serial upload batch is: which file is going up, and how far. */
export interface UploadBatchStatus {
  /** 1-based index of the file currently uploading. */
  current: number;
  total: number;
  fileName: string;
  percent: number;
}

/** Per-workspace serial upload queue held above WorkspacePanel remounts. */
export interface UploadBatch {
  queue: globalThis.File[];
  done: number;
  aborted: boolean;
  isBatch: boolean;
}
