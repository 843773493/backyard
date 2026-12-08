import { CancellationTokenSource, type CancellationToken } from "../../../upstream/src/vs/base/common/cancellation.js";
import { DisposableStore, toDisposable, type IDisposable } from "../../../upstream/src/vs/base/common/lifecycle.js";
import type { IQuickInputService } from "../../../upstream/src/vs/platform/quickinput/common/quickInput.js";
import { onGatewayTokenInvalidated } from "../../../../web/src/api/http.js";
import { t } from "../../../../shared/core/i18n/index.js";
import { workspaceContext } from "../../workspace/workspaceContext.js";
import type { SearchInvocationOptions } from "../target.js";

/** 调用身份独立于查询；原 Picker hide 后的已确认动作继续持有它。 */
export class SearchInvocation {
  readonly gatewayId = workspaceContext.getSnapshot().gatewayId;
  private readonly cancellation = new CancellationTokenSource();
  readonly token = this.cancellation.token;
  private readonly lifetime = new DisposableStore();
  private references = 0;
  private closed = false;

  constructor() {
    this.lifetime.add(toDisposable(onGatewayTokenInvalidated(0, () => this.cancellation.cancel())));
    this.lifetime.add(toDisposable(workspaceContext.subscribe(() => {
      if (workspaceContext.getSnapshot().gatewayId !== this.gatewayId) this.cancellation.cancel();
    })));
  }

  assert(): void {
    if (this.closed || this.token.isCancellationRequested) throw new Error(t('quickAccess.identityChangedSelect'));
  }

  retain(): IDisposable {
    if (this.closed) throw new Error(t('quickAccess.identityChangedSelect'));
    this.references++;
    return toDisposable(() => {
      this.references--;
      // 原 Controller 同步 hide／dispose 后才调用 accept，允许它在同一栈接住调用身份。
      queueMicrotask(() => {
        if (this.references || this.closed) return;
        this.closed = true;
        this.lifetime.dispose();
        this.cancellation.dispose(true);
      });
    });
  }

  async run<Result>(action: () => Result | Promise<Result>): Promise<Result> {
    this.assert();
    const hold = this.retain();
    try { return await action(); }
    finally { hold.dispose(); }
  }
}

export function bindSearchInvocation(options: SearchInvocationOptions, lifetime: DisposableStore, invalidate: () => void): SearchInvocation {
  const invocation = options.searchInvocation ??= new SearchInvocation();
  lifetime.add(invocation.retain());
  lifetime.add(invocation.token.onCancellationRequested(invalidate));
  if (invocation.token.isCancellationRequested) invalidate();
  return invocation;
}

/** 原生 onShow 的当前 owner 一旦被另一 Quick Input 接管，旧流程永久失去返回权。 */
export async function handoffSearchInput<Result>(invocation: SearchInvocation, quickInput: IQuickInputService,
  choose: (token: CancellationToken) => Promise<Result>, returned: (result: Result) => void | Promise<void>): Promise<void> {
  await invocation.run(async () => {
    const cancellation = new CancellationTokenSource(invocation.token);
    let owner: IQuickInputService['currentQuickInput'], taken = false;
    const show = quickInput.onShow(() => {
      const current = quickInput.currentQuickInput;
      if (!owner) owner = current;
      else if (current !== owner) { taken = true; cancellation.cancel(); }
    });
    try {
      const pending = choose(cancellation.token);
      owner ??= quickInput.currentQuickInput;
      const result = await pending;
      if (taken) return;
      invocation.assert();
      await returned(result);
    } finally { show.dispose(); cancellation.dispose(); }
  });
}

/** 原 Picker 同步动作保持同步；异步 resolver 持有身份直到动作结算。 */
export function runSearchAction<Result>(options: unknown, action: () => Result): Result {
  const invocation = (options as SearchInvocationOptions | undefined)?.searchInvocation;
  if (!invocation) return action();
  invocation.assert();
  const hold = invocation.retain();
  try {
    const result = action();
    if (result instanceof Promise) return result.finally(() => hold.dispose()) as Result;
    hold.dispose();
    return result;
  } catch (error) { hold.dispose(); throw error; }
}
