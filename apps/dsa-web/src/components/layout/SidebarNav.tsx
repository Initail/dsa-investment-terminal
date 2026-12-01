import React, { useState } from 'react';
import { Activity, BarChart3, Bell, BriefcaseBusiness, Database, Gauge, Home, LogOut, MessageSquareQuote, Search, Settings2, TrendingUp } from 'lucide-react';
import { NavLink, useLocation } from 'react-router-dom';
import { useAuth } from '../../contexts/AuthContext';
import { useAgentChatStore } from '../../stores/agentChatStore';
import { useUiLanguage } from '../../contexts/UiLanguageContext';
import type { UiTextKey } from '../../i18n/uiText';
import { cn } from '../../utils/cn';
import { ConfirmDialog } from '../common/ConfirmDialog';
import { StatusDot } from '../common/StatusDot';
import { UiLanguageToggle } from '../i18n/UiLanguageToggle';
import { ThemeToggle } from '../theme/ThemeToggle';

type SidebarNavProps = {
  collapsed?: boolean;
  onNavigate?: () => void;
  variant?: 'default' | 'rail' | 'header';
  brandMeta?: React.ReactNode;
  tools?: React.ReactNode;
};

type NavItem = {
  key: string;
  labelKey: UiTextKey;
  to: string;
  icon: React.ComponentType<{ className?: string }>;
  exact?: boolean;
  badge?: 'completion';
};

type NavGroup = {
  key: 'research' | 'portfolio' | 'system';
  labelKey: UiTextKey;
  items: NavItem[];
};

const NAV_GROUPS: NavGroup[] = [
  {
    key: 'research',
    labelKey: 'layout.navGroup.research',
    items: [
      { key: 'home', labelKey: 'layout.nav.home', to: '/', icon: Home, exact: true },
      { key: 'chat', labelKey: 'layout.nav.chat', to: '/chat', icon: MessageSquareQuote, badge: 'completion' },
      { key: 'screening', labelKey: 'layout.nav.screening', to: '/screening', icon: Search },
    ],
  },
  {
    key: 'portfolio',
    labelKey: 'layout.navGroup.portfolio',
    items: [
      { key: 'portfolio', labelKey: 'layout.nav.portfolio', to: '/portfolio', icon: BriefcaseBusiness },
      { key: 'decision-signals', labelKey: 'layout.nav.decisionSignals', to: '/decision-signals', icon: Activity },
      { key: 'backtest', labelKey: 'layout.nav.backtest', to: '/backtest', icon: BarChart3 },
      { key: 'alerts', labelKey: 'layout.nav.alerts', to: '/alerts', icon: Bell },
    ],
  },
  {
    key: 'system',
    labelKey: 'layout.navGroup.system',
    items: [
      { key: 'data', labelKey: 'layout.nav.dataCenter', to: '/data', icon: Database },
      { key: 'usage', labelKey: 'layout.nav.usage', to: '/usage', icon: Gauge },
      { key: 'settings', labelKey: 'layout.nav.settings', to: '/settings', icon: Settings2 },
    ],
  },
];

export const SidebarNav: React.FC<SidebarNavProps> = ({ collapsed = false, onNavigate, variant = 'default', brandMeta, tools }) => {
  const { authEnabled, logout } = useAuth();
  const location = useLocation();
  const { t } = useUiLanguage();
  const completionBadge = useAgentChatStore((state) => state.completionBadge);
  const [showLogoutConfirm, setShowLogoutConfirm] = useState(false);
  const isRail = variant === 'rail';
  const isHeader = variant === 'header';
  const controlVariant = isHeader ? 'default' : isRail ? 'rail' : 'nav';
  const itemBaseClass = cn(
    'terminal-nav-item group relative flex h-[var(--nav-item-height)] w-full items-center overflow-hidden rounded-md border border-transparent text-sm leading-none text-secondary-text transition-colors',
    collapsed
      ? 'justify-center px-0'
      : 'gap-3 px-[var(--nav-item-padding-x)]'
  );
  const itemInteractiveClass = cn(
    itemBaseClass,
    'hover:bg-[var(--nav-hover-bg)] hover:text-foreground'
  );
  const itemActiveClass = 'border-[var(--nav-active-border)] bg-[var(--nav-active-bg)] font-medium text-[hsl(var(--primary))]';
  const itemIconClass = cn(isRail ? 'h-[18px] w-[18px]' : 'h-5 w-5', 'shrink-0');
  const itemLabelClass = 'truncate';

  return (
    <div className={isHeader ? 'workspace-topnav' : 'flex h-full min-h-0 w-full flex-col'}>
      <div className={cn('terminal-brand', collapsed && 'justify-center')}>
        <div className="terminal-brand-mark">
          <TrendingUp size={19} strokeWidth={2.5} aria-hidden="true" />
        </div>
        {!collapsed ? (
          <div className="min-w-0"><strong>DSA <span>{t('layout.terminal')}</span></strong>{brandMeta}</div>
        ) : null}
      </div>

      <nav className={isHeader ? 'workspace-navlinks' : 'flex min-h-0 flex-1 flex-col gap-0.5 overflow-y-auto'} aria-label={t('layout.mainNav')}>
        {NAV_GROUPS.map((group, groupIndex) => (
          <React.Fragment key={group.key}>
            {!collapsed && !isHeader ? (
              <p
                className={cn(
                  'terminal-nav-group shrink-0 select-none px-3 pb-1 text-xs font-medium text-muted-text',
                  groupIndex > 0 ? 'pt-4' : 'pt-1',
                )}
              >
                {t(group.labelKey)}
              </p>
            ) : !isHeader && groupIndex > 0 ? (
              <div className="my-1 border-t border-border/40" aria-hidden="true" />
            ) : null}
            {group.items.map(({ key, labelKey, to, icon: Icon, exact, badge }) => {
              const label = t(labelKey);
              return (
                <NavLink
                  key={key}
                  to={to}
                  end={exact}
                  onClick={onNavigate}
                  aria-label={label}
                  className={({ isActive }) =>
                    cn(
                      itemInteractiveClass,
                      'shrink-0',
                      isActive ? itemActiveClass : ''
                    )
                  }
                >
                  {({ isActive }) => (
                    <>
                      <Icon className={cn(itemIconClass, isActive ? 'text-[var(--nav-icon-active)]' : 'text-current')} />
                      {!collapsed ? <span className={itemLabelClass}>{label}</span> : null}
                      {badge === 'completion' && completionBadge ? (
                        <StatusDot
                          tone="info"
                          data-testid="chat-completion-badge"
                          className={cn(
                            'absolute right-3 border-2 border-background shadow-[0_0_10px_var(--nav-indicator-shadow)]',
                            collapsed ? 'right-2 top-2' : ''
                          )}
                          aria-label={t('layout.newChatMessage')}
                        />
                      ) : null}
                    </>
                  )}
                </NavLink>
              );
            })}
          </React.Fragment>
        ))}

      </nav>

      <div className={isHeader ? 'workspace-tools' : 'mt-3 flex shrink-0 flex-col gap-0.5 border-t border-border pt-2'}>
        {tools}
        <ThemeToggle
          variant={controlVariant}
          collapsed={collapsed}
          wrapperClassName={isHeader ? undefined : 'w-full'}
          triggerClassName={isHeader ? 'workspace-tool' : itemInteractiveClass}
          triggerActiveClassName={itemActiveClass}
          iconClassName={itemIconClass}
          labelClassName={itemLabelClass}
        />
        <UiLanguageToggle
          variant={controlVariant}
          collapsed={collapsed}
          wrapperClassName={isHeader ? undefined : 'w-full'}
          triggerClassName={isHeader ? 'workspace-tool' : itemInteractiveClass}
          triggerActiveClassName={itemActiveClass}
          iconClassName={itemIconClass}
          labelClassName={itemLabelClass}
        />
      </div>

      {authEnabled ? (
        <button
          type="button"
          onClick={() => setShowLogoutConfirm(true)}
          aria-label={t('layout.logout')}
          className={cn(
            isHeader ? 'workspace-tool workspace-logout' : itemInteractiveClass,
            'shrink-0', !isHeader && (isRail ? 'mt-1.5' : 'mt-5')
          )}
        >
          <LogOut className={itemIconClass} />
          {!collapsed ? <span className={isHeader ? 'sr-only' : itemLabelClass}>{t('layout.logout')}</span> : null}
        </button>
      ) : null}

      <ConfirmDialog
        isOpen={showLogoutConfirm}
        title={t('layout.logoutTitle')}
        message={t(/^\/settings\/?$/.test(location.pathname) ? 'layout.logoutSettingsMessage' : 'layout.logoutMessage')}
        confirmText={t('layout.logoutConfirm')}
        cancelText={t('common.cancel')}
        isDanger
        onConfirm={() => {
          setShowLogoutConfirm(false);
          onNavigate?.();
          void logout();
        }}
        onCancel={() => setShowLogoutConfirm(false)}
      />
    </div>
  );
};
