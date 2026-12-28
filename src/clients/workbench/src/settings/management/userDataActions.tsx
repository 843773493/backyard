import { useLayoutEffect, useRef, useState } from 'react';
import type {
  GatewayUserDataFileDTO, GatewayUserDataImportItemDTO, GatewayUserDataImportResultDTO,
} from '@backyard/protocol/json/gateway/v2/public';
import { t } from '../../../../shared/core/i18n/index.js';
import type { userDataRequests } from '../../../../web/src/api/gateway/userData.js';
import { HttpRequestError } from '../../../../web/src/api/http.js';
import { errorSummary } from '../../../../web/src/utils/errorMessage.js';
import { generateUuid } from '../../../upstream/src/vs/base/common/uuid.js';

type Result = GatewayUserDataImportResultDTO;
type Action = Parameters<ReturnType<typeof userDataRequests>['operation']>[0];
type Props = {
  api: ReturnType<typeof userDataRequests>;
  kind: 'memory' | 'skills' | 'instructions' | 'import';
  owner: string;
  check: () => void;
  record: (id: string, state: string) => void;
};
const button = 'settings-management-form-button';
export const resultLabel = (state: string) => t(`settings.userData.result.${state}`);

export function UserDataActions({ api, kind, owner, check, record }: Props) {
  const [files, setFiles] = useState<GatewayUserDataFileDTO[]>();
  const [items, setItems] = useState<GatewayUserDataImportItemDTO[]>();
  const [selected, setSelected] = useState<string[]>([]);
  const [results, setResults] = useState<Record<string, Result>>({});
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const current = useRef<AbortController | undefined>(undefined);
  useLayoutEffect(() => () => current.current?.abort(), []);
  const close = () => {
    current.current?.abort();
    current.current = undefined;
    setItems(undefined);
    setFiles(undefined);
    setSelected([]);
    setResults({});
    setError('');
    setBusy(false);
  };
  const run = async (work: (signal: AbortSignal) => Promise<void>) => {
    if (current.current) return;
    const request = new AbortController();
    current.current = request;
    setBusy(true);
    setError('');
    try {
      check();
      await work(request.signal);
    } catch (cause) {
      if (!request.signal.aborted) {
        if (cause instanceof HttpRequestError && [401, 403, 503].includes(cause.status)) close();
        setError(errorSummary(cause));
      }
    } finally {
      if (!request.signal.aborted) {
        setBusy(false);
        current.current = undefined;
      }
    }
  };
  const submit = async (input: Action, signal: AbortSignal) => {
    check();
    const id = typeof input === 'string' ? input : input.operation_id;
    const publish = (result: Result) => {
      setResults(previous => ({ ...previous, [id]: result }));
      record(id, result.state);
    };
    // 在交接前记录待核验身份。关闭或失联只取消等待，不允许重发。
    publish({ operation_id: id, state: 'unknown' });
    const result = await api.operation(input, signal);
    signal.throwIfAborted();
    publish(result);
    return result;
  };
  const open = () => run(async signal => {
    if (kind === 'import') {
      const preview = await api.preview(signal);
      signal.throwIfAborted();
      setItems(preview);
      // 预览已由原登记核验，未结清项只提供原操作查询。
      setResults(Object.fromEntries(preview.filter(item => item.state === 'unknown').map(item => [item.operation_id, item])));
    } else {
      const data = await api.files(kind, signal);
      if (!signal.aborted) setFiles(data);
    }
  });
  const confirm = () => run(async signal => {
    for (const item of items ?? []) {
      if (!selected.includes(item.operation_id) || !item.preview_token || results[item.operation_id]) continue;
      const result = await submit({ operation_id: item.operation_id, preview_token: item.preview_token,
        replace: item.state === 'conflict' }, signal);
      if (result.state === 'unknown' || result.state === 'failed') break;
    }
  });
  const outcome = (id: string) => {
    const result = results[id];
    return result && <p aria-live="polite">{resultLabel(result.state)} {result.reason}
      {result.state === 'unknown' && <button type="button" className={button} disabled={busy}
        onClick={() => run(async signal => { await submit(id, signal); })}>{t('settings.userData.verify')}</button>}
    </p>;
  };
  const opened = files || items || busy || error;
  const pending = selected.filter(id => !results[id]).length;
  return <div className="settings-user-data-actions">
    {!opened ? <button type="button" className={button} onClick={open}>{t(`settings.userData.open.${kind}`, owner)}</button>
      : <button type="button" className={button} onClick={close}>{t('settings.userData.close')}</button>}
    {busy && <span aria-live="polite">{t('gateway.diagnostics.loading')}</span>}
    {error && <p className="bkyd-error-notice" role="alert">{error}</p>}
    {opened && <p>{t('settings.userData.destination', owner)}</p>}
    {(files?.length === 0 || items?.length === 0) && <p>{t('settings.userData.empty')}</p>}
    {files?.map(file => <UserFile key={file.name} file={file} busy={busy} outcome={outcome}
      save={(text, operation_id) => run(async signal => {
        await submit({ kind, operation_id, name: file.name, revision: file.revision, text }, signal);
      })} />)}
    {items && <>
      <p>{t('settings.userData.importHint')}</p>
      {items.map(item => {
        const id = item.operation_id;
        const replace = item.state === 'conflict';
        return <article key={id}>
          <strong>{t(`settings.userData.${item.kind}`)} · {item.name}</strong>
          <p>{resultLabel(item.state)} {item.reason}</p>
          {(item.source_text != null || item.target_text != null) && <div className="settings-user-data-diff">
            <div>{t('settings.userData.original')}<pre>{item.source_text ?? t('settings.userData.missing')}</pre></div>
            <div>{t('settings.userData.destination', owner)}<pre>{item.target_text ?? t('settings.userData.missing')}</pre></div>
          </div>}
          {results[id] ? outcome(id) : <label><input type="checkbox" disabled={busy || !item.preview_token || !(item.state === 'create' || replace)}
            checked={selected.includes(id)} onChange={event => setSelected(event.target.checked
              ? [...selected, id] : selected.filter(value => value !== id))} />
            {t(replace ? 'settings.userData.replace' : 'settings.userData.choose', item.name)}</label>}
        </article>;
      })}
      <button type="button" className={button} disabled={busy || !pending || !!error} onClick={confirm}>
        {t('settings.userData.confirm', pending)}
      </button>
    </>}
  </div>;
}

function UserFile({ file, busy, outcome, save }: {
  file: GatewayUserDataFileDTO; busy: boolean; outcome: (id: string) => React.ReactNode;
  save: (text: string, operation: string) => void;
}) {
  const [draft, setDraft] = useState(file.text ?? '');
  const [operation, setOperation] = useState('');
  return <article>
    <strong>{file.name}</strong>
    {file.reason && <p>{file.reason}</p>}
    {file.writable ? <>
      <textarea aria-label={file.name} rows={7} value={draft} disabled={busy || !!operation}
        onChange={event => setDraft(event.target.value)} />
      <button type="button" className={button} disabled={busy || !!operation || draft === file.text}
        onClick={() => { const id = generateUuid(); setOperation(id); save(draft, id); }}>{t('settings.userData.save')}</button>
      {operation && outcome(operation)}
    </> : <pre>{file.text ?? t('settings.userData.missing')}</pre>}
  </article>;
}
