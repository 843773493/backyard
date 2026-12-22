import PanelFeedback from '../feedback/PanelFeedback.js';
import { ActionButton } from '../feedback/ActionButton.js';
import CopyButton from '../feedback/CopyButton.js';
import { t } from "../../../../shared/core/i18n/index.js";
import MarkdownContent from "../chat/MarkdownContent";
import type { useUserQuestions } from "../../hooks/runtime/useUserQuestions";
import TooltipButton from "../overlays/TooltipButton";

export default function ComposerQuestions(questions: ReturnType<typeof useUserQuestions>) {
  return <div className="composer-questions" aria-busy={questions.loading}>
    <div role="list">
      {questions.items.map(item => <article role="listitem" className="composer-question" key={item.question_id}>
        <div className="composer-question-heading">
          <time dateTime={item.created_at}>{new Date(item.created_at).toLocaleString()}</time>
          <div className="composer-question-actions">
            <CopyButton className="composer-status-icon" label={t("chat.actions.copy")} text={item.markdown} iconOnly />
            <TooltipButton type="button" className="composer-status-icon" disabled={Boolean(questions.removing)}
              aria-label={t("composer.questions.delete")} tooltip={t("composer.questions.delete")}
              onClick={() => void questions.remove(item.question_id)}><span className="codicon codicon-trash" aria-hidden="true" /></TooltipButton>
          </div>
        </div>
        <MarkdownContent value={item.markdown} />
      </article>)}
    </div>
    {questions.removeFailed && <span className="feedback-corner"><PanelFeedback message={t("composer.operationFailed")} /></span>}
    {questions.hasMore ? <ActionButton className="thread-status-link" busy={questions.loading} onClick={() => void questions.loadMore()} label={t("composer.questions.more")} /> : null}
    {!questions.loading && questions.count > 0 && !questions.items.length ? <button className="thread-status-link" type="button" onClick={questions.retry}>{t("composer.questions.retry")}</button> : null}
    {!questions.hasMore && questions.loading && !questions.items.length ? <span className="codicon codicon-loading codicon-modifier-spin" aria-label={t("composer.questions.loading")} /> : null}
  </div>;
}
