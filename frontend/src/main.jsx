import React from 'react';
import ReactDOM from 'react-dom/client';
import './index.css';

class ErrorBoundary extends React.Component {
  constructor(props) {
    super(props);
    this.state = { hasError: false, error: null };
  }

  static getDerivedStateFromError(error) {
    return { hasError: true, error };
  }

  componentDidCatch(error, errorInfo) {
    console.error('UI Runtime Error caught by ErrorBoundary:', error, errorInfo);
  }

  render() {
    if (this.state.hasError) {
      return (
        <div style={{ padding: '30px', color: '#f43f5e', background: '#f4f6fa', minHeight: '100vh', fontFamily: 'monospace' }}>
          <h2 style={{ fontSize: '20px', color: '#38bdf8' }}>TradeLab Terminal Error</h2>
          <p style={{ color: '#334155', marginTop: '10px' }}>An error occurred while rendering the dashboard:</p>
          <pre style={{ background: '#ffffff', padding: '16px', borderRadius: '8px', border: '1px solid #cbd5e1', marginTop: '12px', whiteSpace: 'pre-wrap' }}>
            {this.state.error?.toString()}
          </pre>
          <button
            onClick={() => window.location.reload()}
            style={{ marginTop: '16px', padding: '8px 16px', background: '#0284c7', color: '#fff', border: 'none', borderRadius: '6px', cursor: 'pointer' }}
          >
            Reload Terminal
          </button>
        </div>
      );
    }
    return this.props.children;
  }
}

// Branch before importing or mounting any live trading or authentication module.
// The research route runs in the browser only.
const isBacktestingLab = /^\/backtesting-lab\/?$/.test(window.location.pathname);
const BacktestingLab = React.lazy(() => import('./components/BacktestingLab.jsx'));
const LiveTerminal = React.lazy(async () => {
  const [{ default: App }, { AuthProvider }] = await Promise.all([
    import('./App.jsx'),
    import('./context/AuthContext'),
  ]);
  return { default: () => <AuthProvider><App /></AuthProvider> };
});

ReactDOM.createRoot(document.getElementById('root')).render(
  <ErrorBoundary>
    <React.Suspense fallback={<main className="p-4 text-slate-400 text-sm" role="status">Loading TradeLab…</main>}>
      {isBacktestingLab ? <BacktestingLab /> : <LiveTerminal />}
    </React.Suspense>
  </ErrorBoundary>
);
