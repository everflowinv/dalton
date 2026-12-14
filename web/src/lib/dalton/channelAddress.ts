/** True when a channel chat address refers to a personal DM (`<platform>:@me`). */
export function isChannelDmAddress(addr: string): boolean {
  return addr.trim().endsWith(':@me'); // case-sensitive, as the backend's _is_dm_address
}
