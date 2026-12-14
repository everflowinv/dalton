/**
 * Where a composer's panel mounts on a phone: inside the composer box, unless
 * the box is marked `data-panels-on-page` (a host whose card clips overflow,
 * such as the dashboard workbench), in which case the panel floats on the page.
 */
export function phonePanelContainer<T extends HTMLElement>(
  isMobile: boolean,
  container: T | null | undefined,
): T | undefined {
  return isMobile && container && !container.hasAttribute('data-panels-on-page') ? container : undefined;
}
