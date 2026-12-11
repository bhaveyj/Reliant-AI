import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ArrowRight, KeyRound, LoaderCircle } from "lucide-react";
import { useCallback, useState } from "react";
import type { FormEvent } from "react";
import { operatorApi } from "./api";
import { Dashboard } from "./Dashboard";
import { Brand, ErrorNotice } from "./ui";

export function App() {
  const [token, setToken] = useState<string | null>(null);
  const [expired, setExpired] = useState(false);
  const invalidateSession = useCallback(() => {
    setExpired(true);
    setToken(null);
  }, []);

  return token
    ? <Session token={token} unauthorized={invalidateSession} signOut={() => setToken(null)} />
    : <Connect expired={expired} onConnect={(value) => { setExpired(false); setToken(value); }} />;
}

function Session({ token, unauthorized, signOut }: {
  token: string;
  unauthorized: () => void;
  signOut: () => void;
}) {
  const [queryClient] = useState(() => new QueryClient({
    defaultOptions: { queries: { retry: false, refetchOnWindowFocus: false } },
  }));
  const [api] = useState(() => operatorApi(token, unauthorized));
  return (
    <QueryClientProvider client={queryClient}>
      <Dashboard api={api} signOut={signOut} />
    </QueryClientProvider>
  );
}

function Connect({ expired, onConnect }: { expired: boolean; onConnect: (token: string) => void }) {
  const [token, setToken] = useState("");
  const [pending, setPending] = useState(false);
  const [error, setError] = useState<Error | null>(null);

  async function connect(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const value = token.trim();
    if (!value || pending) return;
    setError(null);
    setPending(true);
    try {
      await operatorApi(value, () => {}).list("", null, AbortSignal.timeout(10_000));
      onConnect(value);
    } catch (failure) {
      setError(failure instanceof Error ? failure : new Error("Could not connect. Try again."));
      setPending(false);
    }
  }

  return (
    <div className="connect-view">
      <header className="app-header"><div className="header-inner"><Brand /><span className="header-label">Operator console</span></div></header>
      <main className="connect-card">
        <span className="connect-icon"><KeyRound size={23} aria-hidden="true" /></span>
        <h1>Connect to Reliant AI</h1>
        <p>Enter the operator token configured on your API server.</p>
        {expired && <p role="status">Your session expired. Enter your token to reconnect.</p>}
        <form onSubmit={connect}>
          <label htmlFor="operator-token">Operator token</label>
          <input id="operator-token" type="password" required autoComplete="off" value={token}
            onChange={(event) => setToken(event.target.value)} disabled={pending} />
          {error && <ErrorNotice error={error} />}
          <button className="button primary" disabled={pending || !token.trim()}>
            {pending ? <LoaderCircle className="spin" size={16} aria-hidden="true" /> : <ArrowRight size={16} aria-hidden="true" />}
            {pending ? "Connecting…" : "Open dashboard"}
          </button>
        </form>
      </main>
    </div>
  );
}
