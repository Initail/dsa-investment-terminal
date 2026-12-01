import { useCallback, useId, useLayoutEffect, useRef, useState } from 'react';
import type { KeyboardEvent, ReactNode } from 'react';
import { createPortal } from 'react-dom';
import { Clipboard, Copy, Download, FileImage, Image, Loader2, Share2 } from 'lucide-react';
import { getParsedApiError } from '../../api/error';
import { historyApi } from '../../api/history';
import type { ReportLanguage } from '../../types/analysis';
import { copyTextToClipboard } from '../../utils/clipboard';
import { markdownToPlainText } from '../../utils/markdown';
import { downloadBlob, safeFilenamePart } from '../../utils/reportDownload';
import { getReportText, normalizeReportLanguage } from '../../utils/reportLanguage';
import './report-share.css';

type Layout = 'poster' | 'report';
type Action = Layout | 'plain' | 'markdown' | 'markdownFile' | 'download' | 'copyImage' | 'system';
type Feedback = { message: string; error?: boolean };
type PreparedImage = { layout: Layout; file: File };
type DesktopWindow = Window & {
  dsaDesktop?: {
    renderShareImage?: (recordId: number, layout?: 'report') => Promise<ArrayBuffer>;
    supportsReportShareImage?: boolean;
  };
};
interface ShareImageButtonProps {
  recordId?: number;
  reportTitle: string;
  markdown?: string;
  reportLanguage?: ReportLanguage;
  className?: string;
}

function canShare(file: File) {
  try {
    return typeof navigator.share === 'function' && navigator.canShare?.({ files: [file] }) === true;
  } catch {
    return false;
  }
}

function canCopyImage() {
  return typeof navigator.clipboard?.write === 'function' && typeof ClipboardItem !== 'undefined'
    && (typeof ClipboardItem.supports !== 'function' || ClipboardItem.supports('image/png'));
}

async function imageForRecord(id: number, layout: Layout): Promise<Blob> {
  const desktop = (window as DesktopWindow).dsaDesktop;
  if (desktop?.renderShareImage && (layout === 'poster' || desktop.supportsReportShareImage)) {
    const bytes = layout === 'poster'
      ? await desktop.renderShareImage(id)
      : await desktop.renderShareImage(id, 'report');
    return new Blob([bytes], { type: 'image/png' });
  }
  return layout === 'poster' ? historyApi.getShareImage(id) : historyApi.getShareImage(id, 'report');
}

export function ShareImageButton(props: ShareImageButtonProps) {
  if (props.recordId === undefined && !props.markdown?.trim()) return null;
  return <ShareMenu key={props.recordId ?? props.markdown} {...props} />;
}

function ShareMenu({ recordId, reportTitle, markdown, reportLanguage = 'zh', className = '' }: ShareImageButtonProps) {
  const text = getReportText(normalizeReportLanguage(reportLanguage));
  const labels = text.shareMenu;
  const trigger = useRef<HTMLButtonElement>(null);
  const menu = useRef<HTMLDivElement>(null);
  const menuId = useId();
  const [host, setHost] = useState<HTMLElement | null>(null);
  const [busy, setBusy] = useState<Action | null>(null);
  const [feedback, setFeedback] = useState<Feedback | null>(null);
  const [prepared, setPrepared] = useState<PreparedImage | null>(null);
  const images = useRef<Partial<Record<Layout, PreparedImage>>>({});
  const savedMarkdown = useRef<string | undefined>(undefined);
  const currentAction = useRef<Action | null>(null);
  const revision = useRef(0);
  const filename = safeFilenamePart(reportTitle) + (recordId === undefined ? '' : '-' + recordId);

  useLayoutEffect(() => () => { revision.current++; }, []);

  const close = useCallback((returnFocus: boolean) => {
    revision.current++;
    currentAction.current = null;
    setHost(null);
    setBusy(null);
    setFeedback(null);
    setPrepared(null);
    if (returnFocus) trigger.current?.focus({ preventScroll: true });
  }, []);

  useLayoutEffect(() => {
    if (!host) return;
    menu.current?.querySelector<HTMLButtonElement>('[role=menuitem]')?.focus({ preventScroll: true });
    const isInside = (target: EventTarget | null) => target instanceof Node
      && (menu.current?.contains(target) || trigger.current?.contains(target));
    const outside = (event: PointerEvent) => {
      if (!isInside(event.target)) close(false);
    };
    const escape = (event: globalThis.KeyboardEvent) => {
      if (event.key !== 'Escape') return;
      event.preventDefault();
      event.stopImmediatePropagation();
      close(true);
    };
    document.addEventListener('pointerdown', outside, true);
    document.addEventListener('keydown', escape, true);
    return () => {
      document.removeEventListener('pointerdown', outside, true);
      document.removeEventListener('keydown', escape, true);
    };
  }, [host, close]);

  useLayoutEffect(() => {
    if (!host) return;
    const position = () => {
      const anchor = trigger.current?.getBoundingClientRect();
      const panel = menu.current;
      if (!anchor || !panel) return;
      const parent = host === document.body ? null : host.getBoundingClientRect();
      const left = Math.max(8, (parent?.left ?? 0) + 8);
      const top = Math.max(8, (parent?.top ?? 0) + 8);
      const right = Math.min(window.innerWidth, parent?.right ?? window.innerWidth) - 8;
      const bottom = Math.min(window.innerHeight, parent?.bottom ?? window.innerHeight) - 8;
      const width = Math.max(1, Math.min(280, right - left));
      panel.style.width = width + 'px';
      const below = bottom - anchor.bottom - 4;
      const above = anchor.top - top - 4;
      const upwards = below < panel.scrollHeight && above > below;
      const height = Math.max(1, upwards ? above : below);
      const x = Math.max(left, Math.min(anchor.right - width, right - width));
      const y = upwards ? anchor.top - 4 - Math.min(panel.scrollHeight + 2, height) : anchor.bottom + 4;
      panel.style.maxHeight = height + 'px';
      panel.style.left = (x - (parent?.left ?? 0)) + 'px';
      panel.style.top = (y - (parent?.top ?? 0)) + 'px';
    };
    position();
    const observer = typeof ResizeObserver !== 'undefined' ? new ResizeObserver(position) : null;
    if (menu.current) observer?.observe(menu.current);
    window.addEventListener('resize', position);
    window.addEventListener('scroll', position, true);
    return () => {
      observer?.disconnect();
      window.removeEventListener('resize', position);
      window.removeEventListener('scroll', position, true);
    };
  }, [host, prepared, feedback]);

  const open = () => setHost(trigger.current?.closest<HTMLElement>('[role=dialog]') ?? document.body);
  const navigate = (event: KeyboardEvent<HTMLDivElement>) => {
    if (event.key === 'Tab') { close(true); return; }
    const buttons = Array.from(menu.current?.querySelectorAll<HTMLButtonElement>('[role=menuitem]:not(:disabled)') || []);
    const index = buttons.indexOf(document.activeElement as HTMLButtonElement);
    let target: number;
    switch (event.key) {
      case 'ArrowDown': target = (index + 1) % buttons.length; break;
      case 'ArrowUp': target = (index + buttons.length - 1) % buttons.length; break;
      case 'Home': target = 0; break;
      case 'End': target = buttons.length - 1; break;
      default: return;
    }
    event.preventDefault();
    buttons[target]?.focus();
  };

  const run = async (action: Action) => {
    if (currentAction.current === action) return;
    const token = ++revision.current;
    currentAction.current = action;
    const active = () => revision.current === token;
    setBusy(action);
    setFeedback(null);
    let failure: string = labels.markdownError;
    try {
      if (action === 'poster' || action === 'report') {
        if (recordId === undefined) return;
        failure = labels.imageError;
        setPrepared(null);
        let next = images.current[action];
        if (!next) {
          const blob = await imageForRecord(recordId, action);
          if (!active()) return;
          if (!blob.size || (blob.type && blob.type !== 'image/png')) throw new Error(labels.imageError);
          const suffix = action === 'poster' ? '.png' : '-report.png';
          next = { layout: action, file: new File([blob], filename + suffix, { type: 'image/png' }) };
          images.current[action] = next;
        }
        setPrepared(next);
        setFeedback({ message: labels.imageReady + ' · ' + labels[action] });
      } else if (action === 'download' || action === 'system' || action === 'copyImage') {
        if (!prepared) return;
        const { file } = prepared;
        failure = labels.downloadError;
        if (action === 'system') {
          try {
            await navigator.share({ title: reportTitle, files: [file] });
          } catch (error) {
            if (!active() || (typeof error === 'object' && error !== null && 'name' in error && error.name === 'AbortError')) return;
            downloadBlob(file, file.name);
            setFeedback({ message: labels.fallback });
            return;
          }
          if (active()) setFeedback({ message: labels.shared });
        } else if (action === 'copyImage') {
          failure = labels.clipboardError;
          await navigator.clipboard.write([new ClipboardItem({ 'image/png': file })]);
          if (active()) setFeedback({ message: text.copied });
        } else {
          downloadBlob(file, file.name);
          setFeedback({ message: labels.downloaded });
        }
      } else {
        let source = markdown?.trim() ? markdown : savedMarkdown.current;
        if (!source && recordId !== undefined) {
          source = await historyApi.getMarkdown(recordId);
          if (!active()) return;
          if (source?.trim()) savedMarkdown.current = source;
        }
        if (!source?.trim()) throw new Error(labels.markdownError);
        if (action === 'markdownFile') {
          failure = labels.downloadError;
          downloadBlob(new Blob([source], { type: 'text/markdown;charset=utf-8' }), filename + '.md');
          setFeedback({ message: labels.downloaded });
        } else {
          failure = labels.clipboardError;
          const ok = await copyTextToClipboard(action === 'plain' ? markdownToPlainText(source) : source, { shouldFallback: active });
          if (!active()) return;
          setFeedback(ok ? { message: text.copied } : { message: failure, error: true });
        }
      }
    } catch (error) {
      if (!active()) return;
      const detail = error instanceof Error ? error.message : '';
      let message = detail && detail !== failure ? failure + ' · ' + detail : failure;
      if (action === 'report' || action === 'poster') {
        const { status } = getParsedApiError(error);
        if (detail === 'unsupported_report_image_layout') message = labels.oldServer;
        else if (status === 413) message = labels.tooLarge;
        else if (status === 503) message = labels.unavailable;
      }
      setFeedback({ message, error: true });
    } finally {
      if (active()) {
        currentAction.current = null;
        setBusy(null);
      }
    }
  };

  const row = (action: Action, label: string, icon: ReactNode) => (
    <button type="button" role="menuitem" tabIndex={-1} className="report-share-item"
      aria-disabled={busy === action} onClick={() => void run(action)}>
      {busy === action ? <Loader2 className="animate-spin" /> : icon}<span>{label}</span>
    </button>
  );
  return <>
    <button type="button" ref={trigger} aria-haspopup="menu" aria-expanded={!!host} aria-controls={host ? menuId : undefined}
      aria-label={text.generateShareImage} onClick={() => host ? close(true) : open()}
      onKeyDown={event => { if (event.key === 'ArrowDown' && !host) { event.preventDefault(); open(); } }}
      className={`home-surface-button inline-flex h-10 shrink-0 items-center gap-1.5 rounded-lg px-2.5 text-sm font-medium text-secondary-text hover:text-foreground ${className}`}>
      <Share2 size={17} aria-hidden="true" /><span className="hidden sm:inline">{text.generateShareImage}</span>
    </button>
    {host && createPortal(
      <div ref={menu} id={menuId} role="menu" aria-label={labels.title} onKeyDown={navigate} className="report-share-menu"
        style={{ position: host === document.body ? 'fixed' : 'absolute' }}>
        {row('plain', text.copyPlainText, <Clipboard />)}
        {row('markdown', text.copyMarkdownSource, <Copy />)}
        {row('markdownFile', labels.downloadMarkdown, <Download />)}
        {recordId !== undefined && <>
          <div role="separator" className="report-share-rule" />
          {row('poster', labels.poster, <Image />)}
          {row('report', labels.report, <FileImage />)}
        </>}
        {feedback && <p role={feedback.error ? 'alert' : 'status'} className={feedback.error ? 'report-share-error' : 'report-share-feedback'}>{feedback.message}</p>}
        {busy && <span className="sr-only" role="status">{labels.preparing}</span>}
        {prepared && <>
          <div role="separator" className="report-share-rule" />
          {row('download', labels.download, <Download />)}
          {canCopyImage() && row('copyImage', labels.copyImage, <Copy />)}
          {canShare(prepared.file) && row('system', labels.system, <Share2 />)}
        </>}
      </div>, host)}
  </>;
}

