/** Export only the selected reply's rendered Markdown. No remote URLs enter the screenshot tree. */
const markdownTags = new Set(
  'p br hr div span h1 h2 h3 h4 h5 h6 strong em del code pre blockquote ol ul li table thead tbody tr th td a sup sub'.split(' '),
);

function appendContent(parent: HTMLElement, node: Node, imageLabel: string): void {
  if (node.nodeType === Node.TEXT_NODE) {
    parent.append(node.textContent ?? '');
    return;
  }
  if (!(node instanceof HTMLElement)) return;
  if (node instanceof HTMLImageElement) {
    // Reuse readable, already loaded pixels. Reading a cross-origin image can
    // throw SecurityError; keep its alternative text without fetching it again.
    if (node.complete && node.naturalWidth && node.naturalHeight) {
      const scale = Math.min(1, 1200 / node.naturalWidth, 1600 / node.naturalHeight);
      const canvas = document.createElement('canvas');
      canvas.width = Math.max(1, Math.round(node.naturalWidth * scale));
      canvas.height = Math.max(1, Math.round(node.naturalHeight * scale));
      try {
        const context = canvas.getContext('2d');
        if (context) {
          context.drawImage(node, 0, 0, canvas.width, canvas.height);
          const image = document.createElement('img');
          image.src = canvas.toDataURL('image/png');
          image.alt = node.alt;
          image.width = canvas.width;
          image.height = canvas.height;
          parent.append(image);
          return;
        }
      } catch {
        // The image is not readable in this browser's origin.
      }
    }
    parent.append(node.alt || imageLabel);
    return;
  }
  if (node instanceof HTMLInputElement && node.type === 'checkbox') {
    parent.append(node.checked ? '☑ ' : '☐ ');
    return;
  }
  if (!markdownTags.has(node.localName)) return;
  const element = document.createElement(node.localName);
  if (node instanceof HTMLOListElement && node.hasAttribute('start')) element.setAttribute('start', String(node.start));
  if (node instanceof HTMLTableCellElement && node.style.textAlign) element.style.textAlign = node.style.textAlign;
  node.childNodes.forEach((child) => appendContent(element, child, imageLabel));
  parent.append(element);
}

export class ChatImageTooLongError extends Error {}

export async function renderChatMessageImage(body: HTMLElement, imageLabel: string): Promise<Blob> {
  const staging = document.createElement('div');
  staging.className = 'chat-image-staging';
  staging.setAttribute('aria-hidden', 'true');
  staging.inert = true;
  const sheet = document.createElement('article');
  sheet.className = 'chat-prose chat-image-sheet';
  const columns = Array.from(body.querySelectorAll('tr')).reduce((max, row) => Math.max(max, row.cells.length), 0);
  const width = Math.min(1600, Math.max(800, columns * 112));
  sheet.style.width = `${width}px`;
  body.childNodes.forEach((node) => appendContent(sheet, node, imageLabel));
  staging.append(sheet);
  document.body.append(staging);
  try {
    const { toBlob } = await import('html-to-image');
    const height = Math.max(sheet.offsetHeight, sheet.scrollHeight, 1);
    const pixelRatio = Math.min(2, 16384 / height, Math.sqrt(16000000 / (width * height)));
    if (pixelRatio < 1) throw new ChatImageTooLongError();
    const image = await toBlob(sheet, { width, height, pixelRatio, skipFonts: true, fontEmbedCSS: '' });
    if (!image || image.size === 0) throw new Error('Empty chat image');
    return image;
  } finally {
    staging.remove();
  }
}
