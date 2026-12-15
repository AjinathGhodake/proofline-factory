import { memo } from 'react';
import { REJECTED, SHIPPED, Task, Worker } from './api';
import { clip } from './util';

// The factory floor from the old page, redrawn as React SVG: stations, a conveyor of work orders, and lamps.
const ST: Record<string, { x: number; y: number; m: string }> = {
  spec: { x: 90, y: 150, m: 'desk' }, planner: { x: 250, y: 150, m: 'board' }, test_writer: { x: 430, y: 150, m: 'desk' },
  coder: { x: 610, y: 150, m: 'desk' }, inspector: { x: 790, y: 150, m: 'scanner' }, browser: { x: 970, y: 150, m: 'screen' },
  dispatcher: { x: 250, y: 400, m: 'mail' }, supervisor: { x: 600, y: 400, m: 'clock' }, reporter: { x: 950, y: 400, m: 'press' },
};
const BELT = 270;
const LAMP: Record<string, string> = { working: '#3ddc84', waiting: '#ffab2e', blocked: '#ff4d4d', idle: '#4a4f58' };

function Machine({ kind, x, y, on }: { kind: string; x: number; y: number; on: boolean }) {
  const base = (w: number, h: number) => <rect x={x - w / 2} y={y} width={w} height={h} rx={6} fill="url(#metal)" stroke="#111" strokeWidth={2} />;
  const scr = on ? '#2a7fbf' : '#163246';
  switch (kind) {
    case 'desk': return <g>{base(110, 44)}<rect x={x - 26} y={y - 34} width={52} height={32} rx={3} fill="#0f1a24" stroke="#111" strokeWidth={2} /><rect x={x - 22} y={y - 30} width={44} height={24} fill={scr} /><rect x={x - 4} y={y - 2} width={8} height={4} fill="#111" /></g>;
    case 'board': return <g>{base(110, 44)}<rect x={x - 46} y={y - 70} width={92} height={62} rx={3} fill="#d8dbe0" stroke="#111" strokeWidth={3} />{['#ffc21a', '#5aa9ff', '#3ddc84'].map((c, i) => <rect key={i} x={x - 38 + i * 28} y={y - 62} width={22} height={14} fill={c} />)}</g>;
    case 'scanner': return <g>{base(120, 44)}<path d={`M${x - 50} ${y} V${y - 62} H${x + 50} V${y}`} fill="none" stroke="#4b525e" strokeWidth={10} /><rect className={on ? 'beam on' : 'beam'} x={x - 44} y={y - 56} width={88} height={6} fill="#ff4d4d" opacity={on ? 0.8 : 0} /></g>;
    case 'screen': return <g>{base(110, 44)}<rect x={x - 40} y={y - 56} width={80} height={52} rx={4} fill="#0f1a24" stroke="#111" strokeWidth={3} /><rect x={x - 34} y={y - 50} width={68} height={40} fill={scr} /><circle cx={x - 10} cy={y - 30} r={4} fill="#ffc21a" /></g>;
    case 'mail': return <g>{base(110, 36)}{[0, 1, 2].map(i => <rect key={i} x={x - 45 + i * 32} y={y - 30} width={26} height={26} rx={2} fill="#c79a5a" stroke="#111" strokeWidth={2} />)}</g>;
    case 'clock': return <g>{base(100, 36)}<circle cx={x} cy={y - 30} r={26} fill="#d8dbe0" stroke="#111" strokeWidth={3} /><line className={on ? 'hand on' : 'hand'} x1={x} y1={y - 30} x2={x} y2={y - 48} stroke="#111" strokeWidth={3} style={{ transformOrigin: `${x}px ${y - 30}px` }} /><line x1={x} y1={y - 30} x2={x + 12} y2={y - 30} stroke="#ff4d4d" strokeWidth={3} /></g>;
    case 'press': return <g>{base(110, 36)}<rect x={x - 34} y={y - 46} width={68} height={44} rx={3} fill="#3a404b" stroke="#111" strokeWidth={2} /><rect x={x - 24} y={y - 40} width={48} height={8} fill="#e9eaec" /><rect x={x - 24} y={y - 28} width={36} height={6} fill="#8b919c" /></g>;
  }
  return null;
}

function Station({ w }: { w: Worker }) {
  const s = ST[w.id];
  if (!s) return null;
  const { x, y } = s, on = w.status === 'working';
  return (
    <g className={`station ${w.status}`} opacity={w.status === 'idle' ? 0.55 : 1}>
      <title>{`${w.name}: ${w.status}${w.doing ? ' · ' + w.doing : ''}`}</title>
      <ellipse cx={x} cy={y + 48} rx={70} ry={9} fill="#0007" />
      <Machine kind={s.m} x={x} y={y} on={on} />
      <g transform={`translate(${x - 2},${y + 2})`}>
        <rect x={-16} y={8} width={32} height={34} rx={9} fill="#2f6fb3" stroke="#111" strokeWidth={2} />
        <rect x={-16} y={8} width={32} height={9} fill="#ffc21a" opacity={0.9} />
        <rect className="arm" x={-24} y={10} width={9} height={22} rx={4} fill="#2f6fb3" stroke="#111" strokeWidth={2} />
        <rect className="arm arm2" x={15} y={10} width={9} height={22} rx={4} fill="#2f6fb3" stroke="#111" strokeWidth={2} />
        <circle cx={0} cy={-2} r={12} fill="#e8b98f" stroke="#111" strokeWidth={2} />
        <path d="M-14 -4 A14 13 0 0 1 14 -4 L16 -2 H-16 Z" fill="#ffc21a" stroke="#111" strokeWidth={2} />
      </g>
      <circle className={`lampsvg ${w.status}`} cx={x + 52} cy={y - 6} r={8} fill={LAMP[w.status] || LAMP.idle} stroke="#111" strokeWidth={2} />
      <text x={x} y={y + 66} fill="#e9eaec" fontSize={16} fontWeight={700} textAnchor="middle">{w.name}</text>
      <text x={x} y={y + 84} fill="#8b919c" fontSize={13} textAnchor="middle">{clip(w.doing, 30)}</text>
    </g>
  );
}

function Boxes({ tasks, onOpen }: { tasks: Task[]; onOpen: (id: string) => void }) {
  const done = tasks.filter(t => SHIPPED.includes(t.status));
  const rej = tasks.filter(t => REJECTED.includes(t.status));
  const wait = tasks.filter(t => !SHIPPED.includes(t.status) && !REJECTED.includes(t.status) && t.status !== 'running');
  return (
    <g>
      {tasks.map(t => {
        let x: number, y = BELT - 22, i: number;
        if (SHIPPED.includes(t.status)) { i = done.indexOf(t); x = 975 + (i % 6) * 33; y -= Math.floor(i / 6) * 26; }
        else if (t.status === 'running') { x = ST.coder.x - 30; }
        else if (REJECTED.includes(t.status)) { i = rej.indexOf(t); x = ST.inspector.x + 40 + (i % 5) * 34; y = BELT + 44; }
        else { i = wait.indexOf(t); x = 40 + (i % 8) * 34; }
        const isRej = REJECTED.includes(t.status), ok = SHIPPED.includes(t.status);
        const fill = isRej ? '#8a4b4b' : ok ? '#c79a5a' : t.status === 'running' ? '#e0b070' : '#a98452';
        return (
          <g key={t.id} className="box" transform={`translate(${x},${y})`} onClick={() => onOpen(t.id)} role="button" tabIndex={0}
             onKeyDown={e => { if (e.key === 'Enter') onOpen(t.id); }} aria-label={`${t.id}: ${t.title} (${t.status})`}>
            <title>{`${t.id}: ${t.title} (${t.status}) · click for details`}</title>
            <rect width={30} height={24} rx={3} fill={fill} stroke="#111" strokeWidth={2} />
            <line x1={0} y1={8} x2={30} y2={8} stroke="#0005" strokeWidth={2} />
            <text x={15} y={20} fontSize={10} textAnchor="middle" fill="#111" fontWeight={700}>{t.id}</text>
            {ok && <text x={22} y={8} fontSize={14} fill="#0a7a3a" fontWeight={900}>✓</text>}
            {isRej && <text x={22} y={8} fontSize={14} fill="#ff4d4d" fontWeight={900}>✗</text>}
          </g>
        );
      })}
    </g>
  );
}

export const FactoryFloor = memo(function FactoryFloor({ workers, tasks, onOpen }: { workers: Worker[]; tasks: Task[]; onOpen: (id: string) => void }) {
  const moving = workers.some(w => w.status === 'working');
  return (
    <svg className="floor" viewBox="0 0 1200 500" role="img" aria-label="Factory floor with workers at their stations">
      <defs>
        <pattern id="hz" width={20} height={20} patternUnits="userSpaceOnUse" patternTransform="rotate(45)"><rect width={10} height={20} fill="#ffc21a" /><rect x={10} width={10} height={20} fill="#111" /></pattern>
        <pattern id="tile" width={60} height={60} patternUnits="userSpaceOnUse"><rect width={60} height={60} fill="#1a1d22" /><path d="M60 0H0V60" fill="none" stroke="#22262c" strokeWidth={2} /></pattern>
        <linearGradient id="metal" x1={0} y1={0} x2={0} y2={1}><stop offset={0} stopColor="#4b525e" /><stop offset={1} stopColor="#2b3038" /></linearGradient>
      </defs>
      <rect width={1200} height={500} fill="url(#tile)" />
      <rect x={20} y={345} width={1160} height={10} fill="url(#hz)" opacity={0.45} />
      <rect x={20} y={BELT - 4} width={1160} height={40} rx={8} fill="#0e0f12" />
      <rect x={26} y={BELT} width={1148} height={30} rx={6} fill="url(#metal)" />
      <line className={moving ? 'belt on' : 'belt'} x1={30} y1={BELT + 15} x2={1170} y2={BELT + 15} stroke="#1a1d22" strokeWidth={22} strokeDasharray="6 14" />
      {Array.from({ length: 19 }, (_, i) => <circle key={i} cx={40 + i * 60} cy={BELT + 33} r={5} fill="#0b0c0e" />)}
      <text x={30} y={BELT + 62} fill="#8b919c" fontSize={14}>IN: work orders</text>
      <text x={1170} y={BELT + 62} fill="#8b919c" fontSize={14} textAnchor="end">SHIPPED to main</text>
      {workers.map(w => <Station key={w.id} w={w} />)}
      <Boxes tasks={tasks} onOpen={onOpen} />
    </svg>
  );
});
