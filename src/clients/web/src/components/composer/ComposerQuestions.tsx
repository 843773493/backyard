import PanelFeedback from '../feedback/PanelFeedback.js';
import { ActionButton } from '../feedback/ActionButton.js';
import CopyButton from '../feedback/CopyButton.js';
import { useContext, useMemo } from "react";
import { ComposerDiagnosticsContext } from "./ComposerDiagnosticsContext";
import { errorMessage } from "../../utils/errorMessage";
import { copyItemAction, useChatHover, useChatItemMenu } from "../chat/itemContextMenu";
import { formatDate, t } from "../../../../shared/core/i18n/index.js";
import MarkdownContent from "../chat/MarkdownContent";
import type { useUserQuestions } from "../../hooks/runtime/useUserQuestions";
import TooltipButton from "../overlays/TooltipButton";

type Questions = ReturnType<typeof useUserQuestions> & { onQuote?: (markdown: string) => Promise<void> };

// 只提取独占首行的纯文本标题。链接、代码和嵌套标记仍交给原 Markdown 渲染器。
function questionParts(markdown: string) {
  const first = /^ {0,3}(?:\*\*([^*\r\n]+)\*\*|#{1,6}[ \t]+([^\r\n]+))[ \t]*(?:\r\n?|\n)/.exec(markdown);
  const title = (first?.[1] ?? first?.[2])?.trim();
  const body = first && markdown.slice(first[0].length);
  return title && body?.trim() && !/[\[\]<>*_\x60\\&~]|\s#+$/.test(title)
    ? { title, body } : { title: undefined, body: markdown };
}

function Question({ item, onQuote, removing, remove }: Pick<Questions, "onQuote" | "removing" | "remove"> & {
  item: Questions["items"][number];
}) {
  const { title, body } = useMemo(() => questionParts(item.markdown), [item.markdown]);
  const date = new Date(item.created_at);
  const today = date.toDateString() === new Date().toDateString();
  const { short, full } = useMemo(() => ({
    short: formatDate(date, { ...(!today && { month: "2-digit", day: "2-digit" }), hour: "2-digit", minute: "2-digit", hourCycle: "h23" }),
    full: formatDate(date, { dateStyle: "medium", timeStyle: "medium" }),
  }), [item.created_at, today]);
  const hover = useChatHover([
    ...(title ? [{ label: t("resources.metadata.title"), value: title }] : []),
    { label: t("chat.turn.messageSentAt"), value: full },
  ]);
  const report = useContext(ComposerDiagnosticsContext);
  const quote = () => onQuote?.(item.markdown);
  const discard = () => remove(item.question_id);
  const menu = useChatItemMenu(() => [
    { id: "quoteQuestion", label: t("composer.questions.quote"), tooltip: t("composer.questions.quoteHint"), enabled: !!onQuote, run: quote },
    { ...copyItemAction(item.markdown), label: t("composer.questions.copy") },
    { id: "deleteQuestion", label: t("composer.questions.delete"), tooltip: t("composer.questions.delete"),
      separatorBefore: true, enabled: !removing, run: discard },
  ]);
  return <article {...menu} role="listitem" className="composer-question">
    <div className="composer-question-heading">
      <div className="composer-question-meta" ref={hover}>
        {title && <strong>{title}</strong>}
        <time dateTime={item.created_at} aria-label={full}>{short}</time>
      </div>
      <div className="composer-question-actions">
        <TooltipButton type="button" className="composer-status-icon" disabled={!onQuote}
          aria-label={t("composer.questions.quote")} tooltip={t("composer.questions.quote")}
          onClick={() => void quote()?.catch(error => report(errorMessage(error)))}>
          <span className="codicon codicon-quote" aria-hidden="true" />
        </TooltipButton>
        <CopyButton className="composer-status-icon" label={t("chat.actions.copy")} text={item.markdown} iconOnly />
        <TooltipButton type="button" className="composer-status-icon" disabled={removing}
          aria-label={t("composer.questions.delete")} tooltip={t("composer.questions.delete")}
          onClick={() => void discard()}><span className="codicon codicon-trash" aria-hidden="true" /></TooltipButton>
      </div>
    </div>
    <MarkdownContent value={body} />
  </article>;
}

export default function ComposerQuestions(questions: Questions) {
  return <div className="composer-questions" aria-busy={questions.loading}>
    <div role="list">
      {questions.items.map(item => <Question key={item.question_id} item={item} onQuote={questions.onQuote}
        removing={questions.removing} remove={questions.remove} />)}
    </div>
    {questions.removeFailed && <span className="feedback-corner"><PanelFeedback message={t("composer.operationFailed")} /></span>}
    {questions.hasMore ? <ActionButton className="thread-status-link" busy={questions.loading} onClick={() => void questions.loadMore()} label={t("composer.questions.more")} /> : null}
    {!questions.loading && questions.count > 0 && !questions.items.length ? <button className="thread-status-link" type="button" onClick={questions.retry}>{t("composer.questions.retry")}</button> : null}
    {!questions.hasMore && questions.loading && !questions.items.length ? <span className="codicon codicon-loading codicon-modifier-spin" aria-label={t("composer.questions.loading")} /> : null}
  </div>;
}
