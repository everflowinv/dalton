import type { CompanyMemberOption } from '@/pages/Monitors/api';

/** How a company member reads in a picker: name with email (or id), else email or id. */
export function formatCompanyMemberLabel(
  member: Pick<CompanyMemberOption, 'name' | 'email' | 'user_id'>,
): string {
  return member.name ? `${member.name} (${member.email || member.user_id})` : member.email || member.user_id;
}
