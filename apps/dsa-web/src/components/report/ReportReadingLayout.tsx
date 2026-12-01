import { useEffect, useId, useRef, useState, type ReactNode } from 'react';

type Section = { heading: HTMLElement; id: string; label: string };

export function ReportReadingLayout({ children, contentsLabel }: { children: ReactNode; contentsLabel: string }) {
  const article = useRef<HTMLElement>(null);
  const prefix = useId();
  const [sections, setSections] = useState<Section[]>([]);
  const [activeId, setActiveId] = useState('');

  useEffect(() => {
    const root = article.current;
    if (!root) return;
    const readHeadings = () => {
      const headings = Array.from(root.querySelectorAll<HTMLElement>('h1, h2, h3'))
        .filter((heading) => !heading.closest('.report-original-plan'));
      const entries = headings.map((heading, index) => {
        const text = (heading.textContent ?? '').trim();
        const id = heading.id && !heading.id.startsWith(prefix) ? heading.id : `${prefix}-section-${index}`;
        heading.id = id;
        heading.tabIndex = -1;
        return { heading, id, label: text.replace(/^[^\p{L}\p{N}]+/u, '') || text };
      });
      setSections(entries.filter((section) => section.label));
    };
    readHeadings();
    // The held-position plan can arrive after the Markdown has rendered.
    const observer = new MutationObserver(readHeadings);
    observer.observe(root, { childList: true, subtree: true, characterData: true });
    return () => observer.disconnect();
  }, [prefix]);

  useEffect(() => {
    const scroller = article.current?.closest('.drawer-scroll');
    if (!scroller || sections.length < 2) return;
    let frame = 0;
    const update = () => {
      const top = scroller.getBoundingClientRect().top + 24;
      let current = sections[0];
      for (const section of sections) {
        if (section.heading.getBoundingClientRect().top > top) break;
        current = section;
      }
      setActiveId(current.id);
      frame = 0;
    };
    const onScroll = () => { if (!frame) frame = requestAnimationFrame(update); };
    update();
    scroller.addEventListener('scroll', onScroll, { passive: true });
    return () => {
      scroller.removeEventListener('scroll', onScroll);
      cancelAnimationFrame(frame);
    };
  }, [sections]);

  function jump(id: string) {
    const section = sections.find((entry) => entry.id === id);
    if (!section) return;
    section.heading.focus({ preventScroll: true });
    section.heading.scrollIntoView({ block: 'start' });
    setActiveId(id);
  }

  return (
    <div className="report-reading-layout" data-with-contents={sections.length > 1}>
      {sections.length > 1 && (
        <nav className="report-contents" aria-label={contentsLabel}>
          <div className="report-contents-title">{contentsLabel}</div>
          <select aria-label={contentsLabel} value={activeId || sections[0].id} onChange={(event) => jump(event.target.value)}>
            {sections.map(({ id, label }) => <option key={id} value={id}>{label}</option>)}
          </select>
          <ul>
            {sections.map(({ id, label }) => (
              <li key={id}><a href={`#${id}`} aria-current={id === activeId ? 'location' : undefined}
                onClick={(event) => { event.preventDefault(); jump(id); }}>{label}</a></li>
            ))}
          </ul>
        </nav>
      )}
      <article ref={article} className="report-paper">{children}</article>
    </div>
  );
}
