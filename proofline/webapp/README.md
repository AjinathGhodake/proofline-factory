# Proofline web UI

React + TypeScript + Vite. `npm run build` compiles the whole app into one file, `../web/index.html`,
which `proofline/ui.py` serves (it serves nothing else from disk). No Node is needed at run time.

```bash
cd proofline/webapp
npm install
npm run dev     # http://localhost:5173, proxies /api to a running `proofline ui` (PROOFLINE_UI=http://127.0.0.1:8792)
npm run build   # writes ../web/index.html; commit it
```

The previous single-file page is kept at `../web/legacy.html` for reference.

Layout: `TopBar` (run state, freeze countdown, actions, KPIs) · tabs Overview (needs attention, pipeline,
factory floor, now thinking) · Work orders (+ task drawer) · Activity (floor log, AI calls, transcripts) ·
Models · Requirements · Logs · Setup. Shortcuts: 1–7 switch tabs, `?` for help, Esc closes a panel.
