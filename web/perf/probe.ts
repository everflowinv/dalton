/**
 * In-page probe, injected with page.addInitScript before the app loads. The
 * function is serialised into the page, so everything it uses is declared
 * inside it.
 *
 * Between start() and stop() it collects:
 *  - frames: requestAnimationFrame gaps (what the eye sees);
 *  - long tasks (> 50 ms main-thread tasks) and Long Animation Frames, with
 *    LoAF script attribution (which function / file made the frame late);
 *  - interactions: Event Timing entries that carry an interactionId, i.e. the
 *    same data INP is computed from (duration = input delay + processing +
 *    presentation, rounded by the browser to 8 ms);
 *  - React commits, counted through the DevTools global hook, which React
 *    calls on every commit in dev and production builds.
 */
export function installProbe(autoStart = false): void {
  type Loaf = { start: number; duration: number; blockingDuration: number; scripts: { name: string; duration: number }[] };
  type Interaction = { name: string; start: number; duration: number; inputDelay: number; processing: number; presentation: number; target: string };
  const w = window as unknown as Record<string, unknown>;
  const S = {
    running: autoStart,
    t0: autoStart ? performance.now() : 0,
    gaps: [] as number[],
    longTasks: [] as { start: number; duration: number }[],
    loafs: [] as Loaf[],
    interactions: [] as Interaction[],
    commits: 0,
  };
  let last = 0;
  const tick = (now: number) => {
    if (S.running && last) S.gaps.push(now - last);
    last = now;
    requestAnimationFrame(tick);
  };
  requestAnimationFrame(tick);

  const observe = (type: string, cb: (e: PerformanceEntry) => void, extra: Record<string, unknown> = {}) => {
    try {
      new PerformanceObserver((list) => { for (const e of list.getEntries()) cb(e); }).observe({ type, buffered: false, ...extra } as PerformanceObserverInit);
    } catch { /* entry type unsupported in this browser */ }
  };
  observe('longtask', (e) => { if (S.running) S.longTasks.push({ start: e.startTime, duration: e.duration }); });
  observe('long-animation-frame', (e) => {
    if (!S.running) return;
    const f = e as PerformanceEntry & { blockingDuration: number; scripts?: { invoker?: string; sourceFunctionName?: string; sourceURL?: string; duration: number }[] };
    S.loafs.push({
      start: f.startTime,
      duration: f.duration,
      blockingDuration: f.blockingDuration,
      scripts: (f.scripts ?? []).map((s) => {
        const file = (s.sourceURL || '').replace(/^https?:\/\/[^/]+/, '').replace(/\?.*$/, '');
        return { name: `${s.sourceFunctionName || s.invoker || '(anonymous)'} @ ${file || '(inline)'}`, duration: s.duration };
      }),
    });
  });
  observe('event', (e) => {
    const ev = e as PerformanceEventTiming & { interactionId?: number };
    if (!S.running || !ev.interactionId) return;
    const t = ev.target as Element | null;
    S.interactions.push({
      name: ev.name,
      start: ev.startTime,
      duration: ev.duration,
      inputDelay: ev.processingStart - ev.startTime,
      processing: ev.processingEnd - ev.processingStart,
      presentation: ev.startTime + ev.duration - ev.processingEnd,
      target: t ? `${t.tagName.toLowerCase()}${t.getAttribute('data-ref') ? `[${t.getAttribute('data-ref')}]` : ''}${t.getAttribute('aria-expanded') !== null ? '[aria-expanded]' : ''}` : '',
    });
  }, { durationThreshold: 16 });

  // Counts commits only. Installed only when no DevTools extension owns the hook.
  if (!w.__REACT_DEVTOOLS_GLOBAL_HOOK__) {
    w.__REACT_DEVTOOLS_GLOBAL_HOOK__ = {
      supportsFiber: true,
      renderers: new Map(),
      inject() { return 1; },
      checkDCE() {},
      onCommitFiberRoot() { if (S.running) S.commits += 1; },
      onCommitFiberUnmount() {},
      onPostCommitFiberRoot() {},
      setStrictMode() {},
    };
  }

  const pct = (xs: number[], p: number) => {
    if (!xs.length) return 0;
    const s = [...xs].sort((a, b) => a - b);
    return s[Math.min(s.length - 1, Math.floor((p / 100) * s.length))];
  };
  const r1 = (x: number) => Math.round(x * 10) / 10;

  w.__perf = {
    start() {
      S.running = true;
      S.t0 = performance.now();
      S.gaps = []; S.longTasks = []; S.loafs = []; S.interactions = []; S.commits = 0;
      last = 0;
    },
    stop() {
      S.running = false;
      const durationMs = performance.now() - S.t0;
      const frame = 1000 / 60;
      const dropped = S.gaps.reduce((n, g) => n + Math.max(0, Math.round(g / frame) - 1), 0);
      const scripts = new Map<string, number>();
      for (const f of S.loafs) for (const s of f.scripts) scripts.set(s.name, (scripts.get(s.name) || 0) + s.duration);
      const interactions = [...S.interactions].sort((a, b) => b.duration - a.duration);
      return {
        durationMs: Math.round(durationMs),
        frames: S.gaps.length,
        fps: durationMs > 0 ? r1(S.gaps.length / (durationMs / 1000)) : 0,
        gapP50: r1(pct(S.gaps, 50)),
        gapP95: r1(pct(S.gaps, 95)),
        gapMax: r1(Math.max(0, ...S.gaps)),
        droppedFrames60: dropped,
        framesOver50: S.gaps.filter((g) => g > 50).length,
        longTasks: S.longTasks.length,
        longTaskMs: Math.round(S.longTasks.reduce((n, t) => n + t.duration, 0)),
        longTaskMax: Math.round(Math.max(0, ...S.longTasks.map((t) => t.duration))),
        totalBlockingMs: Math.round(S.longTasks.reduce((n, t) => n + Math.max(0, t.duration - 50), 0)),
        loafs: S.loafs.length,
        loafMax: Math.round(Math.max(0, ...S.loafs.map((f) => f.duration))),
        loafBlockingMs: Math.round(S.loafs.reduce((n, f) => n + f.blockingDuration, 0)),
        loafTopScripts: [...scripts].sort((a, b) => b[1] - a[1]).slice(0, 12).map(([name, ms]) => [name, Math.round(ms)]),
        commits: S.commits,
        interactions: interactions.slice(0, 20).map((i) => ({ ...i, start: Math.round(i.start), inputDelay: Math.round(i.inputDelay), processing: Math.round(i.processing), presentation: Math.round(i.presentation) })),
        inpLikeMs: interactions.length ? interactions[0].duration : null,
        domNodes: document.getElementsByTagName('*').length,
      };
    },
  };
}
