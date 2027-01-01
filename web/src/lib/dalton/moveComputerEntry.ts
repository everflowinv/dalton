import { isDaltonBuild } from '@/config/brand';

/** Whether a computer's menu offers moving the whole of it. Dalton leaves it out until the company decides to open it. */
export const offersComputerMove = !isDaltonBuild;
