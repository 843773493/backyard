import { expect, test } from "bun:test";
import { sharedObservation } from "./sharedObservation";

test("分发中退订不再交付，新加入者只回放一次，异常和旧源迟到均不影响新观察", async () => {
  type Receive = (value: number) => void;
  const observe = sharedObservation<Receive, { latest?: number }>(() => ({}), (state, listener) => {
    if (state.latest !== undefined) listener(state.latest);
  });
  const sources: { signal: AbortSignal; send: Receive; end: () => void }[] = [];
  const subscribe = (signal: AbortSignal, listener: Receive) => observe("same", listener, signal,
    (signal, state, notify) => new Promise<void>(end => {
      sources.push({ signal, end, send(value) {
        state.latest = value;
        notify(receive => receive(value));
      } });
    }));
  const first = new AbortController(), second = new AbortController(), third = new AbortController();
  const received: string[] = [];
  const work: Promise<void>[] = [];
  second.abort();
  await subscribe(second.signal, () => { throw new Error("不应启动"); });
  expect(sources).toHaveLength(0);
  const removed = new AbortController();
  work.push(subscribe(first.signal, value => {
    received.push("a" + value);
    removed.abort();
    work.push(subscribe(third.signal, next => received.push("c" + next)));
  }));
  work.push(subscribe(removed.signal, value => received.push("b" + value)));
  sources[0].send(1);
  expect(received).toEqual(["a1", "c1"]);
  await expect(subscribe(first.signal, () => { throw new Error("回放失败"); })).rejects.toThrow("回放失败");
  first.abort();
  expect(sources[0].signal.aborted).toBe(false);
  sources[0].send(2);
  third.abort();
  await Promise.all(work);
  expect(sources[0].signal.aborted).toBe(true);
  const next = new AbortController();
  const reopened = subscribe(next.signal, value => received.push("d" + value));
  sources[0].end();
  await Promise.resolve();
  sources[0].send(3);
  sources[1].send(4);
  expect(received).toEqual(["a1", "c1", "c2", "d4"]);
  sources[1].end();
  await reopened;
  expect(sources[1].signal.aborted).toBe(true);
});

test("来源终止后回调内立即重订，同键只启动一个新来源", async () => {
  let starts = 0;
  const observe = sharedObservation(() => null, () => {});
  const controller = new AbortController();
  const subscribe = () => observe("source", null, controller.signal, async () => {
    if (++starts === 1) throw new Error("上游失败");
  });
  await Promise.all([subscribe().catch(subscribe), subscribe().catch(subscribe)]);
  expect(starts).toBe(2);
});
