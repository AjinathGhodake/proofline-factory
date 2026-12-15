import { createContext, ReactNode, useCallback, useContext, useEffect, useRef, useState } from 'react';
import { Btn } from './ui';

export interface ConfirmOpts { title: string; body?: ReactNode; confirm: string; danger?: boolean; check?: string }
type Resolve = (r: { ok: boolean; checked: boolean }) => void;
const Ctx = createContext<(o: ConfirmOpts) => Promise<{ ok: boolean; checked: boolean }>>(async () => ({ ok: false, checked: false }));

/** One confirm dialog for every action that cannot be taken back (stop, restart, retry, fresh start). */
export function ConfirmProvider({ children }: { children: ReactNode }) {
  const [opts, setOpts] = useState<ConfirmOpts | null>(null);
  const [checked, setChecked] = useState(false);
  const res = useRef<Resolve>();
  const dlg = useRef<HTMLDialogElement>(null);

  const ask = useCallback((o: ConfirmOpts) => new Promise<{ ok: boolean; checked: boolean }>(r => {
    res.current = r; setChecked(false); setOpts(o);
  }), []);
  useEffect(() => { if (opts && dlg.current && !dlg.current.open) dlg.current.showModal(); }, [opts]);
  const close = (ok: boolean) => {
    res.current?.({ ok, checked });
    res.current = undefined;
    dlg.current?.close();
    setOpts(null);
  };
  const blocked = !!opts?.check && !checked;

  return (
    <Ctx.Provider value={ask}>
      {children}
      <dialog ref={dlg} className="confirm" onCancel={e => { e.preventDefault(); close(false); }} aria-labelledby="cf-t">
        {opts && (
          <form method="dialog" onSubmit={e => { e.preventDefault(); if (!blocked) close(true); }}>
            <h3 id="cf-t">{opts.title}</h3>
            {opts.body && <div className="confirm-b">{opts.body}</div>}
            {opts.check && (
              <label className="chk"><input type="checkbox" checked={checked} onChange={e => setChecked(e.target.checked)} /> {opts.check}</label>
            )}
            <div className="confirm-a">
              <Btn variant="ghost" onClick={() => close(false)}>Cancel</Btn>
              <Btn type="submit" variant={opts.danger ? 'danger' : 'primary'} disabled={blocked}>{opts.confirm}</Btn>
            </div>
          </form>
        )}
      </dialog>
    </Ctx.Provider>
  );
}
export const useConfirm = () => useContext(Ctx);
