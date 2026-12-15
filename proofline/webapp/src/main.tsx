import { StrictMode } from 'react';
import { createRoot } from 'react-dom/client';
import { App } from './App';
import { ConfirmProvider } from './confirm';
import { SnapshotProvider, ToastProvider } from './state';
import './styles.css';

createRoot(document.getElementById('root')!).render(
  <StrictMode>
    <ToastProvider>
      <SnapshotProvider>
        <ConfirmProvider>
          <App />
        </ConfirmProvider>
      </SnapshotProvider>
    </ToastProvider>
  </StrictMode>,
);
