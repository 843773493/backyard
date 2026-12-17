/** @param {() => Promise<void>} run
 *  @param {{ onError: (error: unknown) => void, setTimer?: typeof setTimeout, clearTimer?: typeof clearTimeout }} clock */
export function scheduleComponentUpdate(run, { onError, setTimer = setTimeout, clearTimer = clearTimeout }) {
  let cancelled = false;
  /** @param {number} delay */
  function arm(delay) {
    const scheduled = setTimer(async () => {
      try {
        await run();
      } catch (error) {
        onError(error);
      } finally {
        if (!cancelled) timer = arm(60 * 60_000);
      }
    }, delay);
    scheduled.unref?.();
    return scheduled;
  }
  let timer = arm(5 * 60_000);
  return () => {
    cancelled = true;
    clearTimer(timer);
  };
}
