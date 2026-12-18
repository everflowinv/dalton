import { useState } from 'react';
import { useTranslation } from 'react-i18next';
import {
  getPreviewTextSize,
  PREVIEW_TEXT_SIZES,
  setPreviewTextSize,
  type PreviewTextSize,
} from '@/lib/dalton/previewTextSize';
import { SegmentedRow } from '../../components/SettingsLayout';
import { useSettingCopy } from '../../components/useSettingCopy';
import { SETTINGS } from '../../sections';

const PREVIEW_TEXT_SIZE_COPY: Record<PreviewTextSize, { readonly labelKey: string }> = {
  standard: { labelKey: 'settings:dalton.previewTextSizeStandard' },
  large: { labelKey: 'settings:dalton.previewTextSizeLarge' },
  larger: { labelKey: 'settings:dalton.previewTextSizeLarger' },
};

/**
 * Per-device font size and line height setting for Markdown file previews,
 * rendered under Settings -> General -> Display right below Font size.
 */
export function DaltonPreviewTextSizeRow() {
  const { t } = useTranslation();
  const copy = useSettingCopy();
  const [size, setSize] = useState<PreviewTextSize>(getPreviewTextSize);

  return (
    <SegmentedRow
      {...copy(SETTINGS.previewTextSize)}
      value={size}
      onChange={(next) => {
        setPreviewTextSize(next);
        setSize(next);
      }}
      options={PREVIEW_TEXT_SIZES.map((value) => ({
        value,
        label: t(PREVIEW_TEXT_SIZE_COPY[value].labelKey),
      }))}
    />
  );
}
