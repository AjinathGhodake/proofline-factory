import { ReactNode, useEffect, useRef } from 'react';

export type Tone = 'ok' | 'warn' | 'bad' | 'info' | 'mute';

const TONE: Record<string, Tone> = {
  passed: 'ok', 'already-satisfied': 'ok', ok: 'ok', streaming: 'ok', green: 'ok', working: 'ok', running: 'info', applying: 'info',
  pending: 'mute', waiting: 'warn', rate_limited: 'warn', stalled: 'warn', stopping: 'warn',
  blocked: 'bad', failed: 'bad', reverted: 'bad', stale: 'mute', skipped: 'mute', breaker: 'bad', key_rejected: 'bad', stopped: 'mute',
  standby: 'mute', idle: 'mute', cached: 'mute', done: 'ok',
};
export const toneOf = (status: string): Tone => TONE[status] || 'mute';

export function Badge({ status, children, tone }: { status?: string; children?: ReactNode; tone?: Tone }) {
  const t = tone || toneOf(status || '');
  return <span className={`badge t-${t}`}>{children ?? (status || '').replace(/_/g, ' ')}</span>;
}

export function Dot({ tone, pulse }: { tone: Tone; pulse?: boolean }) {
  return <span className={`dot t-${tone}${pulse ? ' pulse' : ''}`} aria-hidden />;
}

export function Panel({ title, actions, children, className = '', id }: { title?: ReactNode; actions?: ReactNode; children: ReactNode; className?: string; id?: string }) {
  return (
    <section className={`panel ${className}`} id={id} aria-label={typeof title === 'string' ? title : undefined}>
      {(title || actions) && (
        <header className="panel-h">
          {title && <h2>{title}</h2>}
          {actions && <div className="panel-a">{actions}</div>}
        </header>
      )}
      {children}
    </section>
  );
}

export function Empty({ children }: { children: ReactNode }) {
  return <div className="empty">{children}</div>;
}

export function Btn({ children, onClick, variant = 'default', disabled, title, type = 'button', small, busy }: {
  children: ReactNode; onClick?: () => void; variant?: 'default' | 'primary' | 'danger' | 'ghost' | 'armed';
  disabled?: boolean; title?: string; type?: 'button' | 'submit'; small?: boolean; busy?: boolean;
}) {
  return (
    <button type={type} className={`btn v-${variant}${small ? ' sm' : ''}`} onClick={onClick} disabled={disabled || busy} title={title} aria-busy={busy || undefined}>
      {busy && <span className="spin" aria-hidden />}
      {children}
    </button>
  );
}

/** A side sheet. Esc or the backdrop closes it; focus moves into it on open and back on close. */
export function Drawer({ open, onClose, title, meta, actions, children, wide }: {
  open: boolean; onClose: () => void; title: ReactNode; meta?: ReactNode; actions?: ReactNode; children: ReactNode; wide?: boolean;
}) {
  const ref = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (!open) return;
    const prev = document.activeElement as HTMLElement | null;
    ref.current?.focus();
    const key = (e: KeyboardEvent) => { if (e.key === 'Escape') onClose(); };
    document.addEventListener('keydown', key);
    return () => { document.removeEventListener('keydown', key); prev?.focus?.(); };
  }, [open, onClose]);
  if (!open) return null;
  return (
    <div className="drawer-wrap" onMouseDown={e => { if (e.target === e.currentTarget) onClose(); }}>
      <div className={`drawer${wide ? ' wide' : ''}`} role="dialog" aria-modal="true" tabIndex={-1} ref={ref}>
        <header className="drawer-h">
          <div className="drawer-t">
            <h3>{title}</h3>
            {meta && <div className="drawer-m">{meta}</div>}
          </div>
          <div className="drawer-a">
            {actions}
            <button className="icon-btn" onClick={onClose} aria-label="Close">✕</button>
          </div>
        </header>
        <div className="drawer-b">{children}</div>
      </div>
    </div>
  );
}

export function Stat({ label, value, sub, tone, big }: { label: string; value: ReactNode; sub?: ReactNode; tone?: Tone; big?: boolean }) {
  return (
    <div className={`stat${big ? ' big' : ''}${tone ? ' t-' + tone : ''}`}>
      <div className="stat-l">{label}</div>
      <div className="stat-v num">{value}</div>
      {sub != null && <div className="stat-s">{sub}</div>}
    </div>
  );
}

export function Seg<T extends string>({ value, options, onChange, label }: { value: T; options: { value: T; label: ReactNode }[]; onChange: (v: T) => void; label: string }) {
  return (
    <div className="seg" role="radiogroup" aria-label={label}>
      {options.map(o => (
        <button key={o.value} role="radio" aria-checked={o.value === value} className={o.value === value ? 'on' : ''} onClick={() => onChange(o.value)}>{o.label}</button>
      ))}
    </div>
  );
}
