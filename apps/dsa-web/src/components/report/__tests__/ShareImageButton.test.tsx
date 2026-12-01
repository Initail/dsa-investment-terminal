import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { historyApi } from '../../../api/history';
import { ShareImageButton } from '../ShareImageButton';

vi.mock('../../../api/history', () => ({ historyApi: { getShareImage: vi.fn(), getMarkdown: vi.fn() } }));
const image = new Blob(['png'], {type: 'image/png'});
const png = vi.mocked(historyApi.getShareImage);
const markdown = vi.mocked(historyApi.getMarkdown);
const download = vi.fn();
const writeText = vi.fn();
const item = (name: string) => screen.getByRole('menuitem', { name });
const click = (name: string) => fireEvent.click(item(name));
const share = () => fireEvent.click(screen.getByRole('button', {name:'分享'}));
const poster = '分享海报 (PNG)';
const full = '完整报告截图 (PNG)';
function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason: unknown) => void;
  const promise = new Promise<T>((ok, fail) => { resolve = ok; reject = fail; });
  return { resolve, reject, promise };
}
const setNavigator = (key: string, value: unknown) =>
  Object.defineProperty(navigator, key, { configurable:true, value });
const setDesktop = (value: unknown) =>
  Object.defineProperty(window, 'dsaDesktop', {configurable:true, value});
function report(id = 17, content?: string) {
  return <ShareImageButton recordId={id} reportTitle={'示例' + id} markdown={content} />;
}

beforeEach(() => {
  vi.resetAllMocks();
  png.mockResolvedValue(image);
  markdown.mockResolvedValue('# 完整报告\n\n**全篇内容**');
  vi.spyOn(URL, 'createObjectURL').mockReturnValue('blob:fixture');
  vi.spyOn(URL, 'revokeObjectURL').mockImplementation(() => {});
  vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(function(this: HTMLAnchorElement) { download(this.download); });
  setDesktop(undefined);
  setNavigator('share', undefined);
  setNavigator('canShare', undefined);
  setNavigator('clipboard', { writeText });
});
afterEach(() => { vi.restoreAllMocks(); vi.unstubAllGlobals(); });

describe('report sharing', () => {
  it('opens on demand, copies plain text or Markdown and downloads the same complete source', async () => {
    render(report());
    share();
    expect(screen.getByRole('menu', {name:'分享报告'})).toBeInTheDocument();
    expect(png).not.toHaveBeenCalled();
    click('复制纯文本');
    await waitFor(() => expect(writeText).toHaveBeenCalledWith(expect.stringContaining('全篇内容')));
    expect(writeText.mock.calls[0][0]).not.toContain('**');
    click('复制 Markdown 源码');
    await waitFor(() => expect(writeText).toHaveBeenCalledWith('# 完整报告\n\n**全篇内容**'));
    click('下载 Markdown (.md)');
    await waitFor(() => expect(download).toHaveBeenCalledWith('示例17-17.md'));
    expect(markdown).toHaveBeenCalledTimes(1);
  });
  it('uses supplied Markdown for a live review and offers images only for saved reports', async () => {
    render(<ShareImageButton reportTitle="大盘复盘" markdown="# 周五复盘" />);
    share(); click('复制 Markdown 源码');
    await waitFor(() => expect(writeText).toHaveBeenCalledWith('# 周五复盘'));
    expect(markdown).not.toHaveBeenCalled();
    expect(screen.queryByRole('menuitem',{name: full})).toBeNull();
  });
  it('keeps the menu open when the LAN clipboard fallback temporarily focuses a textarea', async () => {
    setNavigator('clipboard', undefined);
    const execCommand = vi.fn().mockReturnValue(true);
    Object.defineProperty(document, 'execCommand', { configurable: true, value: execCommand });
    try {
      render(report(17, '# 局域网复制'));
      share(); click('复制 Markdown 源码');
      expect(await screen.findByText('已复制')).toBeInTheDocument();
      expect(execCommand).toHaveBeenCalledWith('copy');
      expect(screen.getByRole('menu')).toBeVisible();
    } finally {
      Reflect.deleteProperty(document, 'execCommand');
    }
  });
  it('uses the poster bridge and the explicit report bridge only when supported', async () => {
    const renderShareImage = vi.fn().mockResolvedValue(new Uint8Array([1]).buffer);
    setDesktop({renderShareImage, supportsReportShareImage:true});
    render(report()); share();
    click(poster); await screen.findByRole('menuitem',{name:'下载 PNG'});
    expect(renderShareImage).toHaveBeenCalledWith(17);
    click(full); await waitFor(() => expect(renderShareImage).toHaveBeenCalledWith(17, 'report'));
    click('下载 PNG'); expect(download).toHaveBeenCalledWith('示例17-17-report.png');
    expect(png).not.toHaveBeenCalled();
  });
  it('obtains the report layout over HTTP for an older desktop bridge', async () => {
    const renderShareImage = vi.fn();
    setDesktop({renderShareImage});
    render(report()); share(); click(full);
    await waitFor(() => expect(png).toHaveBeenCalledWith(17,'report'));
    expect(renderShareImage).not.toHaveBeenCalled();
  });
  it('keeps text and alternate formats usable after a failure, and retries', async () => {
    png.mockRejectedValueOnce(new Error('renderer offline'));
    render(report(17,'# 本地完整文本')); share(); click(full);
    await waitFor(() => expect(screen.getByRole('alert')).toHaveTextContent('renderer offline'));
    click('复制 Markdown 源码');
    await waitFor(() => expect(writeText).toHaveBeenCalledWith('# 本地完整文本'));
    click(full); await screen.findByRole('menuitem',{name:'下载 PNG'});
    click('下载 PNG');
    expect(png).toHaveBeenCalledTimes(2);
    expect(download).toHaveBeenCalledTimes(1);
  });
  it.each([
    [413, '报告超出单张 PNG 的尺寸限制，请下载 Markdown。'],
    [503, '图片生成服务暂时不可用。可重试或下载 Markdown。'],
  ])('shows actionable image error for HTTP %i and leaves Markdown accessible', async (status, message) => {
    png.mockRejectedValueOnce(Object.assign(new Error('HTTP error'), { response: { status } }));
    render(report()); share(); click(full);
    expect(await screen.findByRole('alert')).toHaveTextContent(message);
    expect(item('下载 Markdown (.md)')).toBeEnabled();
  });
  it('supports synchronous native file sharing, cancellation and fallback download on rejection', async () => {
    const nativeShare = vi.fn().mockRejectedValueOnce(new DOMException('cancel','AbortError')).mockRejectedValueOnce(new Error('failed'));
    setNavigator('share',nativeShare); setNavigator('canShare',() => true);
    render(report()); share(); click(poster);
    const action = await screen.findByRole('menuitem',{name:'系统分享'});
    expect(nativeShare).not.toHaveBeenCalled();
    fireEvent.click(action); expect(nativeShare).toHaveBeenCalledTimes(1);
    await waitFor(() => expect(action).toHaveAttribute('aria-disabled', 'false'));
    expect(download).not.toHaveBeenCalled();
    fireEvent.click(action); await waitFor(() => expect(download).toHaveBeenCalledWith('示例17-17.png'));
  });
  it('copies a prepared PNG in the click handler only on supported browsers', async () => {
    const write = vi.fn().mockResolvedValue(undefined);
    class Item {
      readonly types: Record<string, Blob>;
      constructor(types: Record<string, Blob>) { this.types = types; }
    }
    vi.stubGlobal('ClipboardItem',Item); setNavigator('clipboard',{writeText,write});
    render(report()); share(); click(full);
    const action = await screen.findByRole('menuitem',{name:'复制图片'});
    fireEvent.click(action);
    expect(write).toHaveBeenCalledWith([new Item({'image/png': expect.any(File)})]);
    expect(await screen.findByText('已复制')).toBeInTheDocument();
  });
  it('ignores synchronous double clicks and late completions after A → B → A', async () => {
    const pending = deferred<Blob>(); png.mockReturnValueOnce(pending.promise);
    const {rerender} = render(report(7)); share();
    const trigger = item(full);
    await act(async () => { trigger.click(); trigger.click(); });
    expect(png).toHaveBeenCalledTimes(1);
    rerender(report(8)); rerender(report(7));
    await act(async () => { pending.resolve(image); });
    expect(screen.queryByRole('menu')).toBeNull();
    share(); expect(screen.queryByRole('menuitem',{name:'下载 PNG'})).toBeNull();
    click(full); await screen.findByRole('menuitem',{name:'下载 PNG'});
    expect(png).toHaveBeenCalledTimes(2);
  });
  it('ignores a native share rejecting after unmount and never downloads a stale image', async () => {
    const pending = deferred<void>(); setNavigator('share',() => pending.promise); setNavigator('canShare',() => true);
    const {unmount} = render(report()); share(); click(poster);
    fireEvent.click(await screen.findByRole('menuitem',{name:'系统分享'})); unmount();
    await act(async () => { pending.reject(new Error('obsolete')); });
    expect(download).not.toHaveBeenCalled();
  });
  it('ignores a late Markdown read after selecting a different report', async () => {
    const pending = deferred<string>(); markdown.mockReturnValueOnce(pending.promise);
    const {rerender} = render(report()); share(); click('复制纯文本'); rerender(report(18));
    await act(async () => { pending.resolve('# 旧报告'); }); expect(writeText).not.toHaveBeenCalled();
  });
  it('opens inside a drawer, focuses the first item and handles arrow, Escape and outside pointer', () => {
    render(<div role="dialog">{report()}<button>外部</button></div>); share();
    const menu = within(screen.getByRole('dialog')).getByRole('menu');
    expect(item('复制纯文本')).toHaveFocus();
    fireEvent.keyDown(menu,{key:'ArrowDown'}); expect(item('复制 Markdown 源码')).toHaveFocus();
    fireEvent.keyDown(menu,{key:'Escape'}); expect(screen.queryByRole('menu')).toBeNull();
    expect(screen.getByRole('button',{name:'分享'})).toHaveFocus();
    share(); fireEvent.pointerDown(screen.getByText('外部')); expect(screen.queryByRole('menu')).toBeNull();
  });
});

