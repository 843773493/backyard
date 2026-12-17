import { TooltipText } from '../overlays/TooltipButton.js';

/** 保留文件名，优先截断目录；不将展示用字符串解析成资源地址。 */
export default function PathLabel({ path, prefix = '', hint = prefix + path }: {
  path: string; prefix?: string; hint?: string;
}) {
  const directory = path.replace(/[\\/]$/, '');
  const split = Math.max(directory.lastIndexOf('/'), directory.lastIndexOf('\\')) + 1;
  return <TooltipText className="feedback-path" tabIndex={0} tooltip={hint}>
    {(prefix || split > 0) && <span>{prefix}{path.slice(0, split)}</span>}
    <span>{path.slice(split)}</span>
  </TooltipText>;
}
