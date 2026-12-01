import { afterEach, describe, expect, it, vi } from 'vitest';
import { ChatImageTooLongError, renderChatMessageImage } from '../chatMessageImage';

const { toBlob } = vi.hoisted(() => ({ toBlob: vi.fn() }));
vi.mock('html-to-image', () => ({ toBlob }));

describe('chat PNG capture', () => {
  afterEach(() => { vi.restoreAllMocks(); toBlob.mockReset(); });

  it('isolates the selected Markdown and excludes resource URLs, even on failure', async () => {
    const reply = document.createElement('div');
    reply.innerHTML = '<h2>选中回答</h2><table><tr><td>12</td></tr></table><a href="https://example.invalid/link">数据</a><img src="https://example.invalid/private.png" alt="走势">';
    toBlob.mockImplementation(async (sheet: HTMLElement, options) => {
      expect(sheet.querySelector('h2')?.textContent).toBe('选中回答');
      expect(sheet.querySelector('td')?.textContent).toBe('12');
      expect(sheet.textContent).toContain('走势');
      expect(sheet.innerHTML).not.toContain('example.invalid');
      expect(options).toMatchObject({ skipFonts: true, fontEmbedCSS: '' });
      throw new Error('image unavailable');
    });
    await expect(renderChatMessageImage(reply, '图片')).rejects.toThrow('image unavailable');
    expect(document.querySelector('.chat-image-staging')).toBeNull();
  });

  it('declines an oversized image before rasterizing and removes its staging element', async () => {
    vi.spyOn(HTMLElement.prototype, 'offsetHeight', 'get').mockReturnValue(25000);
    await expect(renderChatMessageImage(document.createElement('div'), '图片')).rejects.toBeInstanceOf(ChatImageTooLongError);
    expect(toBlob).not.toHaveBeenCalled();
    expect(document.querySelector('.chat-image-staging')).toBeNull();
  });
});
