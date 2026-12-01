import type React from 'react';
import { useEffect, useRef, useState } from 'react';
import { ArrowRight, TrendingUp } from 'lucide-react';
import { ThemeToggle } from '../components/theme/ThemeToggle';
import './terminal-home.css';
import { Button, Input } from '../components/common';
import { UiLanguageToggle } from '../components/i18n/UiLanguageToggle';
import { useNavigate, useSearchParams } from 'react-router-dom';
import type { ParsedApiError } from '../api/error';
import { isParsedApiError } from '../api/error';
import { useAuth } from '../hooks';
import { useUiLanguage } from '../contexts/UiLanguageContext';
import { SettingsAlert } from '../components/settings';
import { resolveLoginRedirect } from '../utils/loginRedirect';

const LoginPage: React.FC = () => {
  const { login, passwordSet, setupState } = useAuth();
  const { t } = useUiLanguage();
  const navigate = useNavigate();

  // Set page title
  useEffect(() => {
    document.title = t('login.pageTitle');
  }, [t]);
  const [searchParams] = useSearchParams();
  const redirect = resolveLoginRedirect(searchParams.get('redirect'));

  const [password, setPassword] = useState('');
  const [passwordConfirm, setPasswordConfirm] = useState('');
  const [isSubmitting, setIsSubmitting] = useState(false);
  const [error, setError] = useState<string | ParsedApiError | null>(null);
  const mountedRef = useRef(true);
  const submittingRef = useRef(false);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  const isFirstTime = setupState === 'no_password' || !passwordSet;

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (isSubmitting || submittingRef.current) return;
    setError(null);
    if (isFirstTime && password !== passwordConfirm) {
      setError(t('login.passwordMismatch'));
      return;
    }
    submittingRef.current = true;
    setIsSubmitting(true);
    try {
      const result = await login(password, isFirstTime ? passwordConfirm : undefined);
      if (!mountedRef.current) return;
      if (result.success) {
        navigate(redirect, { replace: true });
      } else {
        setError(result.error ?? t('login.loginFailed'));
      }
    } finally {
      submittingRef.current = false;
      if (mountedRef.current) {
        setIsSubmitting(false);
      }
    }
  };

  return (
    <div className="terminal-login">
      <header className="terminal-login-bar">
        <div className="terminal-login-brand">
          <span className="terminal-login-mark" aria-hidden="true"><TrendingUp size={19} strokeWidth={2.5} /></span>
          <span>Daily Stock Analysis</span>
        </div>
        <div className="terminal-login-preferences">
          <ThemeToggle />
          <UiLanguageToggle />
        </div>
      </header>

      <main className="terminal-login-main">
        <section className="terminal-login-card" aria-labelledby="login-title">
          <h1 id="login-title">{isFirstTime ? t('login.setupTitle') : t('login.adminLogin')}</h1>
          <p className="terminal-login-description">
            {isFirstTime ? t('login.setupDescription') : t('login.loginDescription')}
          </p>
          <form onSubmit={handleSubmit} className="terminal-login-form">
            <Input
              id="password"
              type="password"
              appearance="login"
              allowTogglePassword
              iconType="password"
              label={isFirstTime ? t('login.adminPassword') : t('login.loginPassword')}
              placeholder={isFirstTime ? t('login.setupPasswordPlaceholder') : t('login.loginPasswordPlaceholder')}
              value={password}
              onChange={(e) => setPassword(e.target.value)}
              disabled={isSubmitting}
              autoFocus
              autoComplete={isFirstTime ? 'new-password' : 'current-password'}
            />

            {isFirstTime && (
              <Input
                id="passwordConfirm"
                type="password"
                appearance="login"
                allowTogglePassword
                iconType="password"
                label={t('login.confirmPassword')}
                placeholder={t('login.confirmPasswordPlaceholder')}
                value={passwordConfirm}
                onChange={(e) => setPasswordConfirm(e.target.value)}
                disabled={isSubmitting}
                autoComplete="new-password"
              />
            )}
            {error && (
              <SettingsAlert
                title={isFirstTime ? t('login.setupFailed') : t('login.validationFailed')}
                message={isParsedApiError(error) ? error.message : error}
                variant="error"
              />
            )}
            <Button
              type="submit"
              variant="primary"
              size="lg"
              disabled={isSubmitting}
              isLoading={isSubmitting}
              loadingText={isFirstTime ? t('login.setupSubmitting') : t('login.loginSubmitting')}
              className="terminal-login-submit"
            >
              {isFirstTime ? t('login.setupSubmit') : t('login.loginSubmit')}
              <ArrowRight size={16} aria-hidden="true" />
            </Button>
          </form>
        </section>
      </main>
    </div>
  );
};

export default LoginPage;
