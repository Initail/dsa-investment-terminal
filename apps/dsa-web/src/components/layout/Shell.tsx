import type React from 'react';
import { useEffect, useState } from 'react';
import { Menu, Search } from 'lucide-react';
import { Outlet } from 'react-router-dom';
import { Drawer } from '../common/Drawer';
import { SidebarNav } from './SidebarNav';
import { CommandPalette } from './CommandPalette';
import { DesktopUpdateIndicator } from './DesktopUpdateIndicator';
import { useUiLanguage } from '../../contexts/UiLanguageContext';

type ShellProps = {
  children?: React.ReactNode;
};

const beijingClock = new Intl.DateTimeFormat('en-GB', {
  timeZone: 'Asia/Shanghai', month: '2-digit', day: '2-digit',
  hour: '2-digit', minute: '2-digit', hourCycle: 'h23',
});

function MarketClock() {
  const { t } = useUiLanguage();
  const [now, setNow] = useState(() => new Date());
  useEffect(() => {
    const timer = window.setTimeout(() => setNow(new Date()), 60000 - (now.getTime() % 60000));
    return () => window.clearTimeout(timer);
  }, [now]);
  const parts = Object.fromEntries(beijingClock.formatToParts(now).map(({ type, value }) => [type, value]));
  return (
    <div className="terminal-clock">
      <span>{t('layout.beijingTime')}</span>
      <time dateTime={now.toISOString()} aria-label={t('layout.beijingTime')}>
        {`${parts.month}/${parts.day} ${parts.hour}:${parts.minute}`}
      </time>
    </div>
  );
}

export const Shell: React.FC<ShellProps> = ({ children }) => {
  const [mobileOpen, setMobileOpen] = useState(false);
  const [paletteOpen, setPaletteOpen] = useState(false);
  const { t } = useUiLanguage();

  useEffect(() => {
    if (!mobileOpen) {
      return undefined;
    }

    const handleResize = () => {
      if (window.innerWidth >= 1024) {
        setMobileOpen(false);
      }
    };

    window.addEventListener('resize', handleResize);
    return () => {
      window.removeEventListener('resize', handleResize);
    };
  }, [mobileOpen]);

  return (
    <div>
      <div
        className="terminal-workspace min-h-screen bg-background text-foreground"
        aria-hidden={paletteOpen ? true : undefined}
        inert={paletteOpen || undefined}
      >
        <header className="terminal-toolbar">
          <button
            type="button"
            onClick={() => setMobileOpen(true)}
            className="terminal-menu-button workspace-tool"
            aria-label={t('layout.openNav')}
          >
            <Menu size={18} />
          </button>
          <SidebarNav
            variant="header"
            brandMeta={<MarketClock />}
            tools={<>
              <button type="button" onClick={() => setPaletteOpen(true)} aria-label={t('palette.open')} className="workspace-tool">
                <Search size={16} aria-hidden="true" />
              </button>
              <DesktopUpdateIndicator />
            </>}
          />
        </header>
        <main className="terminal-content min-h-0 min-w-0 touch-pan-y">
          {children ?? <Outlet />}
        </main>

        <Drawer
          isOpen={mobileOpen}
          onClose={() => setMobileOpen(false)}
          title={t('layout.navMenu')}
          width="max-w-xs"
          zIndex={90}
          side="left"
        >
          <SidebarNav onNavigate={() => setMobileOpen(false)} />
        </Drawer>
      </div>

      <CommandPalette
        isOpen={paletteOpen}
        onClose={() => setPaletteOpen(false)}
        onToggle={() => setPaletteOpen((prev) => !prev)}
      />
    </div>
  );
};
