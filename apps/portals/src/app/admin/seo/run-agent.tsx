"use client";

import { useState, useTransition } from "react";

import { runSeoAgent } from "./actions";

/** Lance l’agent SEO tout de suite (il tourne aussi chaque matin). */
export function RunAgentButton() {
  const [pending, start] = useTransition();
  const [msg, setMsg] = useState<{ ok: boolean; text: string }>();
  return (
    <span style={{ display: "inline-flex", flexDirection: "column", gap: 6, alignItems: "flex-end" }}>
      <button
        className="btn primary"
        disabled={pending}
        onClick={() => {
          setMsg(undefined);
          start(async () => {
            const res = await runSeoAgent();
            setMsg(res.ok ? { ok: true, text: "Analyse lancée : rechargez la page dans une à deux minutes." } : { ok: false, text: res.error });
          });
        }}
      >
        {pending ? "Lancement…" : "Lancer l’analyse maintenant"}
      </button>
      {msg && <span role={msg.ok ? "status" : "alert"} className={msg.ok ? "muted" : "error"} style={{ fontSize: 13 }}>{msg.text}</span>}
    </span>
  );
}
