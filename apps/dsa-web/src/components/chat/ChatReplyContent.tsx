import { useRef, useState } from 'react';
import Markdown, { type Components } from 'react-markdown';
import remarkGfm from 'remark-gfm';
import { useUiLanguage } from '../../contexts/UiLanguageContext';
import { ChatImageTooLongError, renderChatMessageImage } from '../../utils/chatMessageImage';
import { markdownToPlainText } from '../../utils/markdown';
import { downloadBlob, safeFilenamePart } from '../../utils/reportDownload';
import { getReportText } from '../../utils/reportLanguage';

type CopyStatus = 'copied' | 'failed' | undefined;
type ImageStatus = 'generating' | 'copied' | 'copyFailed' | 'failed' | 'tooLong' | null;
const markdownComponents: Components = {
  table: ({ children }) => <div className="chat-table-scroll"><table>{children}</table></div>,
};

interface Props {
  id: string;
  content: string;
  plainStatus: CopyStatus;
  markdownStatus: CopyStatus;
  onCopy: (key: string, value: string) => Promise<void>;
  onDownloadMarkdown: () => void;
}

export function ChatReplyContent({ id, content, plainStatus, markdownStatus, onCopy, onDownloadMarkdown }: Props) {
  const { language, t } = useUiLanguage();
  const text = getReportText(language);
  const body = useRef<HTMLDivElement>(null);
  const busy = useRef(false);
  const [imageStatus, setImageStatus] = useState<ImageStatus>(null);
  const copyLabel = (status: CopyStatus, label: string) => status === 'copied' ? text.copied : status === 'failed' ? text.copyFailed : label;
  const canCopyImage = typeof ClipboardItem !== 'undefined' && typeof navigator.clipboard?.write === 'function'
    && (typeof ClipboardItem.supports !== 'function' || ClipboardItem.supports('image/png'));
  const imageDisabled = imageStatus === 'generating' || !content.trim();

  async function exportImage(copy: boolean) {
    const target = body.current;
    if (!target || busy.current) return;
    busy.current = true;
    setImageStatus('generating');
    let tooLong = false;
    try {
      const image = renderChatMessageImage(target, t('chat.imageAlt')).then((blob) => {
        if (body.current !== target) throw new Error('Chat message changed');
        return blob;
      }).catch((error) => {
        tooLong = error instanceof ChatImageTooLongError;
        throw error;
      });
      if (copy) {
        // Start writing during the click gesture (also required by Safari).
        void image.catch(() => {});
        await navigator.clipboard.write([new ClipboardItem({ 'image/png': image })]);
      } else {
        downloadBlob(await image, `assistant-message-${safeFilenamePart(id)}.png`);
      }
      if (body.current === target) setImageStatus(copy ? 'copied' : null);
    } catch {
      if (body.current === target) setImageStatus(tooLong ? 'tooLong' : copy ? 'copyFailed' : 'failed');
    } finally {
      busy.current = false;
    }
  }

  return (
    <>
      <div className="chat-prose" ref={body}>
        <Markdown remarkPlugins={[remarkGfm]} components={markdownComponents}>{content}</Markdown>
      </div>
      <div className="chat-message-actions">
        <button type="button" className="chat-copy-btn" aria-description={t('chat.copyPlain')}
          onClick={() => onCopy(`plain:${id}`, markdownToPlainText(content))}>
          {copyLabel(plainStatus, text.copy)}
        </button>
        <button type="button" className="chat-copy-btn" onClick={() => onCopy(`markdown:${id}`, content)}>
          {copyLabel(markdownStatus, t('chat.copyMarkdown'))}
        </button>
        <button type="button" className="chat-copy-btn" aria-label={t('chat.exportMessageAria')} onClick={onDownloadMarkdown}>
          {t('chat.downloadMarkdown')}
        </button>
        {canCopyImage && <button type="button" className="chat-copy-btn" disabled={imageDisabled} onClick={() => exportImage(true)}>
          {t('chat.copyPng')}
        </button>}
        <button type="button" className="chat-copy-btn" disabled={imageDisabled} onClick={() => exportImage(false)}>
          {t('chat.downloadPng')}
        </button>
      </div>
      {imageStatus && <div role="status" className="mt-1 text-xs text-secondary-text">
        {t(imageStatus === 'generating' ? 'chat.imageGenerating' : imageStatus === 'copied' ? 'chat.imageCopied' :
          imageStatus === 'tooLong' ? 'chat.imageTooLong' : imageStatus === 'copyFailed' ? 'chat.imageCopyFailed' : 'chat.imageFailed')}
      </div>}
    </>
  );
}
