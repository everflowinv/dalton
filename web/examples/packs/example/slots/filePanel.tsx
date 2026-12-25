import { useState, type ReactNode } from 'react';
import { BookMarked } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { DropdownMenuItem } from '@/components/ui/dropdown-menu';
import type { PageMenuActionProps } from '@/lib/dalton/pageMenuAction';
import type { FilePanelPart } from '@/packs/slots/filePanel';
import { paperSource } from '../paperAccount';

function ExamplePageAction() {
  return null;
}

/** Non-finance sample menu offer proving `PageAction.MenuOffer` keeps state outside menu content. */
function ExamplePageMenuOffer({
  page,
  children,
}: {
  page: PageMenuActionProps;
  children: (item: ReactNode) => ReactNode;
}): ReactNode {
  const { t } = useTranslation();
  const [saved, setSaved] = useState(false);
  return children(
    <DropdownMenuItem
      disabled={Boolean(page.disabled)}
      onSelect={() => setSaved(true)}
      data-testid="example-page-menu-offer"
    >
      <BookMarked className="h-3.5 w-3.5" />
      <span className="flex-1">
        {saved
          ? t('example:filePanel.bookmarkedPage', { path: page.path })
          : t('example:filePanel.bookmarkPage')}
      </span>
    </DropdownMenuItem>,
  );
}

const filePanel: FilePanelPart = {
  tabs: {},
  bodies: {},
  sources: [paperSource],
  pageActions: [
    {
      key: 'example-bookmark',
      Action: ExamplePageAction,
      MenuOffer: ExamplePageMenuOffer,
    },
  ],
};

export default filePanel;
